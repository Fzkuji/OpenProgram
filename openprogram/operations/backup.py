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

Credentials are the one deliberate opt-out: ``CREDENTIAL_ENTRIES`` and the
secret fields of the files in ``INCLUDED`` are left out unless the user passes
``--include-credentials``, which prints a plaintext-credential warning.

A conversation is archived as it is at one moment, its record with the files
it names, and whoever writes it meanwhile neither waits nor loses anything.

Archives land in ``<state>/backups/`` as ``<profile>-<timestamp>.tar.gz``
with mode 0600. ``openprogram backup`` creates its snapshots here.
"""

from __future__ import annotations

import io
import json
import logging
import os

from openprogram.host._platform.filesystem import (
    O_BINARY, PRIVATE_DIRECTORY_MODE, deep_directory, is_directory_link, make_staging_directory,
    remove_file, remove_tree, replace_file,
)
import secrets
import shutil
import sqlite3
import stat
import tarfile
import time
from collections.abc import Callable, Iterable
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path, PurePath
from typing import Any

from openprogram.state.files.last_good import BACKUP_SUFFIX, UNREADABLE_SUFFIX

_log = logging.getLogger(__name__)

# Top-level entries worth preserving. Anything not listed is skipped.
# Keep this list in sync with docs/server/backup.html when it changes.
INCLUDED: tuple[str, ...] = (
    "memory",  # memory workspace (core.md, topics, timeline, ...)
    "knowledge",  # knowledge collections: their sources, notes and the text of their web pages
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
    "plugin-data",  # what a plugin's own hooks and servers keep
    "marketplaces.json",
    "mcp_servers.json",
    "models",
    "commands",
    "owner.json",
    "projects",
    "worktrees.json",
    "usage.db",  # usage/accounting history
    "revisions.jsonl",  # Workflow versions, approvals and budgets
    "programs",  # installed programs and the user's own
    "workflows",  # the layout programs/ replaced, until it is migrated
    "applications",  # the layout programs/ replaced, until it is migrated
    "workflow_archives",  # archived versions of the user's Workflows
    "recordings",  # recorded Workflow demonstrations and provider recordings
    "scheduler",  # scheduled jobs
    "evals",  # tests known to fail now and then
    "audit",  # tamper-evident audit chain database
    "security",  # dataflow taint ledger and security provenance policies
    "always_on",  # always-on agents
    "memory-spaces",  # memory kept per agent
    "output-styles",
    "plugin-trust.json",
    "plugins-enabled.json",
    "conversations",  # one record (SQLite) and its files for each conversation
    # Claude Code and Codex calls, kept after their files are deleted. After the
    # conversations, which say what sessions a private one ran in.
    "harnesses.db",
    "project-file-history",  # earlier versions of project documents
    "imports",  # which external sessions were imported, so none is imported twice
    "AGENTS.md",  # the user's instructions for every project
    "api_files",  # tenant-scoped /v1/files uploads, batch results, and file metadata
    "api_batches",  # /v1/batches async job queue and status records
    "forge",  # pull requests under automatic repair, and certificates of Git hosts
    "sandboxes",  # runs of the automatic pull request repair
    "object_store",  # files that earlier versions stored here
    "extension-pins.json",  # extension supply-chain SHA-256 trust pins
    "project-commands.json",  # the commands a person set for each project folder
    "folder-trust.json",  # which folders' own files take effect, by the person's answer
    "own-computers.json",  # what is shared with each paired computer, and what both had last
)

# Whole top-level credential entries included only with --include-credentials, also named on that page.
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
    "event_accounts.json",  # mailboxes, calendar addresses and tokens that event tasks read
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
    "trash", "project-snapshots",
    "shadow-git",  # file copies of an earlier version, deleted 30 days after their last write
    "logs", "user_errors.jsonl", "run-state", "mutation-locks",
    "file_operations.jsonl", "file_operations.lock",  # retry receipts, seven days
    "processes.db", "session-resources.db", "session-resources.changed", "active",  # what is running now
    "limit_continuations.json",  # conversations that go on when a usage limit resets
    "translations",  # what unfinished translations of documents have done, fourteen days
    "own-computers",  # conversations on their way to or from a paired computer, and what the last runs replaced
    "disk-reserve",  # space kept for deleting on a full disk
    "opened-files.json",  # files opened from the Explorer: paths of this computer, outside every project
    "shares",  # links this computer serves and their copies: a restored one would open again
    "private-chats.json",  # sessions of ended private chats that are still to be deleted
    "state_adapter.db",  # pluggable local KV/lock/counter state cache
    "catalog.sqlite", "catalog.lock", "search.sqlite", "search.lock",  # made from conversations/ again
    "release-source",
    "references",  # directory references' clones, cloned again from config.json
    # the installation itself
    "backups", "runtime", "self-updates", "source-repo", "upgrade-state.json",
    "worktrees", "system-access-grant.json", "ssh", "source",
    "runtime-bytecode.json",  # left by versions that kept this record here; it is in the base now
    "desktop-shell",  # left by a development instance of an earlier version
    "sandbox",  # the folders this Windows computer labelled for the write limit
    "deploy-checks", "deploy.json", ".refresh.lock",  # the same
    # live process files and secrets that are issued again
    "web", "web.lock", "web.bootstrap.lock", "mcp_server_token", "browser-cdp-port", "browser-cdp.lock",
    "sandbox_hook_cwd",
    "worker.lock", "worker.log", "worker.pid", "worker.port", "worker.stop",
    "worker.handover", "worker.successor", "worker.successor.plist",  # one worker replacing another
    "worker-service.cmd",
    "desktop-notifications-off",  # the switch of the App on this computer, which the App tells again
    "web-port",  # the free port this machine had at the first start; chosen again
    "web-dev-upstream.json", "web-dev-live.log",  # left by a development instance of an earlier version
    "tailnet",  # this computer's Tailscale node key; another computer signs in as itself
    "standalone",  # only in an exported application's own data folder (interfaces/standalone)
    ".restore.lock", ".restore-journal.d", ".restore-journal.json", ".write-test",
    # a restore asked for in the App, the one that runs, and how it ended
    ".restore-request.json", ".restore-running.json", ".restore-result.json",
    ".backup-result.json",  # the last backup made by the App or by schedule, and how it ended
    ".master.key.lock", ".master.keyring.lock",
)

_MANIFEST_NAME = "backup-manifest.json"

# Never archived, even if nested inside an included entry.
# ``.trash`` holds deleted conversations that are being emptied, and
# ``topics.sqlite`` the words of the Topic files beside it, and
# ``knowledge-index.sqlite`` the passages of a collection's sources.
_SKIP_NAMES = frozenset({"node_modules", "__pycache__", ".DS_Store", ".trash", "topics.sqlite", "knowledge-index.sqlite"})
_SKIP_SUFFIXES = (".lock", ".pid", ".port", ".log", ".sock", "-wal", "-wal.old", "-shm", "-journal")
_SQLITE_SUFFIXES = (".db", ".sqlite", ".sqlite3")
_RECORD_NAME = "record.sqlite"  # a conversation, see openprogram.state.store.record
_HARNESS_USAGE = "harnesses.db"  # calls and sessions of outside agents, see openprogram.models.usage.harnesses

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


def _snapshot_sqlite(source: Path, target: Path) -> bool:
    """Write the SQLite DB ``source``, with its journal, to the file ``target``. ``False`` when it is none."""
    if source.suffix.lower() not in _SQLITE_SUFFIXES:
        return False
    try:
        if source.stat().st_size == 0:
            return False
        with source.open("rb") as handle:
            if handle.read(16) != b"SQLite format 3\x00":
                return False
    except OSError:
        return False
    src_conn = sqlite3.connect(str(source), timeout=10.0)
    dst_conn = sqlite3.connect(str(target), timeout=10.0)
    try:
        src_conn.execute("PRAGMA busy_timeout=10000")
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return True


def _conversation_member(relative: str) -> tuple[str, ...] | None:
    """The path below its conversation of a member that belongs to one, else ``None``."""
    parts = PurePath(relative).parts
    return parts[2:] if len(parts) > 2 and parts[0] == "conversations" and parts[1][0] != "." else None


def _is_record(relative: str) -> bool:
    return _conversation_member(relative) == (_RECORD_NAME,)


def _is_stored_file(relative: str) -> bool:
    """Whether it is a file of ``files/``: named by its content, and never written again."""
    from openprogram.state.store.record.files import is_stored_name

    below = _conversation_member(relative)
    return below is not None and len(below) == 2 and below[0] == "files" and is_stored_name(below[1])


def _snapshot_record(folder: Path, target: Path) -> bool:
    """Write a conversation to ``target``/record.sqlite and ``target``/files, all as it is at one moment.

    Whoever writes it goes on. ``False`` when its owner deleted it meanwhile,
    and nothing in ``target`` when it cannot be read.
    """
    from openprogram.state.store.record import Damaged, Deleted, Record, copy

    record = Record(folder)
    try:
        copy(record, target / _RECORD_NAME, files=True)
    except (Deleted, FileNotFoundError):
        return False
    except Damaged:
        pass
    finally:
        record.close()
    return True


def _remove_unfinished(state: Path) -> None:
    """Delete what a backup that was ended half way left. The caller holds the state lock, so none is being made."""
    folder = state / "backups"
    for left in folder.glob(".holding-*"):
        remove_tree(left, ignore_errors=True)
    # The archive as ``_private_atomic_write`` writes it, and the lock it takes for that name.
    for pattern in (".*.tar.gz.*.tmp", "*.tar.gz.lock"):
        for left in folder.glob(pattern):
            try:
                left.unlink()
            except OSError:
                _log.debug("%s was not deleted", left, exc_info=True)


def remove_unfinished() -> bool:
    """Delete what an ended backup left, unless a backup or a restore is running. Whether it looked."""
    state = _state_dir()
    if not (state / "backups").is_dir():
        return True
    try:
        with _restore_state_lock(state):
            _remove_unfinished(state)
    except RestoreBusyError:
        return False
    return True


@contextmanager
def _holding_folder(state: Path):
    """An empty folder on the volume of the state directory. What an ended backup left goes first."""
    _remove_unfinished(state)
    made = make_staging_directory(backups_dir(), ".holding-")
    try:
        yield made
    finally:
        remove_tree(made, ignore_errors=True)


class _Counted:
    """A file whose reads are counted by a :class:`Meter`."""

    def __init__(self, handle, meter: Meter) -> None:
        self._handle, self._meter = handle, meter

    def read(self, size: int = -1) -> bytes:
        block = self._handle.read(size)
        self._meter.add(len(block))
        return block

    def __getattr__(self, name: str) -> Any:
        return getattr(self._handle, name)


class Meter:
    """Tells ``report`` how far a backup is, at most every :data:`EVERY_SECONDS`.

    A report is ``{"phase", "done", "total"}`` in bytes. The phases are ``writing``, where
    ``total`` is the size of what is archived, and ``checking``, where it is the archive's.
    What ``report`` raises ends the backup.
    """

    EVERY_SECONDS = 0.5

    def __init__(self, report: Callable[[dict[str, Any]], object]) -> None:
        self._report = report
        self._phase, self._done, self._total = "", 0, 0
        self._next = 0.0

    def begin(self, phase: str, total: int) -> None:
        self._phase, self._done, self._total = phase, 0, total
        self._tell()

    def add(self, size: int) -> None:
        self._done += size
        if time.monotonic() >= self._next:
            self._tell()

    def reading(self, handle) -> _Counted:
        return _Counted(handle, self)

    def _tell(self) -> None:
        self._next = time.monotonic() + self.EVERY_SECONDS
        # A file can grow after it was measured.
        self._report({"phase": self._phase, "done": min(self._done, self._total), "total": self._total})


def _size_to_archive(state: Path, names: Iterable[str]) -> int:
    """The bytes of the files that these entries hold, from the folder listings alone."""
    size, folders = 0, []

    def count(path: Path, entry: os.DirEntry | Path) -> None:
        nonlocal size
        try:
            if _excluded(path):
                return
            if entry.is_dir():
                folders.append(path)
            else:
                size += entry.stat().st_size
        except OSError:
            pass    # a writer removed it, or it cannot be read; the archive decides about it

    for name in names:
        root = deep_directory(state / name)
        count(root, root)
    while folders:
        folder = folders.pop()
        try:
            with os.scandir(folder) as found:
                for entry in found:
                    count(folder / entry.name, entry)
        except OSError:
            continue
    return size


# Most of an archive is conversation logs. At this level they come out
# 1% larger than at the strongest one and take half the time to write.
COMPRESS_LEVEL = 6


def create_backup(
    include_credentials: bool = False,
    label: str | None = None,
    *,
    _lock_held: bool = False,
    meter: Meter | None = None,
) -> Path:
    """Write a tar.gz of the in-scope state and return its path. ``meter`` counts what is read for it.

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
                meter=meter,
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

    # The sessions outside agents keep for private conversations, as ``agent:id``.
    private_sessions = _private_sessions_to_remove(state)

    def _add_file(tar: tarfile.TarFile, source: Path, info: tarfile.TarInfo) -> None:
        with open(source, "rb") as handle:
            info.size = os.fstat(handle.fileno()).st_size
            tar.addfile(info, handle if meter is None else meter.reading(handle))

    def _add_conversation(tar: tarfile.TarFile, folder: Path, arcname: str) -> None:
        """The record and the files it names as they are at one moment, then what lies beside it."""
        held = holding / "conversation"
        held.mkdir()
        try:
            if not _snapshot_record(folder, held):
                return
            whole = (held / _RECORD_NAME).exists()
            tar.addfile(tar.gettarinfo(str(folder), arcname=arcname))
            for name in (_RECORD_NAME, "files"):
                # One that cannot be read is archived as it is: a repair can still read most of it.
                if whole and (held / name).exists():
                    _add_tree(tar, held / name, f"{arcname}/{name}")
                elif not whole and (folder / name).exists():
                    _add_tree(tar, folder / name, f"{arcname}/{name}")
            for child in sorted(folder.iterdir()):
                if child.name not in (_RECORD_NAME, "files"):
                    _add_tree(tar, child, f"{arcname}/{child.name}")
        except FileNotFoundError:
            _log.info("%s was removed while it was backed up", folder)
        finally:
            remove_tree(held, ignore_errors=True)

    def _add_tree(tar: tarfile.TarFile, source: Path, arcname: str) -> None:
        """What belongs to a conversation, as it is: an attached database or log is an attachment and not one of ours."""
        if source.is_symlink() if _is_stored_file(arcname) else _excluded(source):
            return
        try:
            info = tar.gettarinfo(str(source), arcname=arcname)
            children = sorted(source.iterdir()) if info.isdir() else ()
            if info.isdir():
                tar.addfile(info)
            elif source.is_file():
                info.type = tarfile.REGTYPE     # a second name of the same content is a file of its own here
                _add_file(tar, source, info)
        except FileNotFoundError:
            return      # a writer replaced or removed it since it was listed
        for child in children:
            _add_tree(tar, child, f"{arcname}/{child.name}")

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
        if PurePath(arcname).parts[:-1] == ("conversations",) and (source / _RECORD_NAME).exists():
            ran_in = _private_conversation_sessions(source)
            if ran_in is None:
                _add_conversation(tar, source, arcname)
            else:
                private_sessions.update(ran_in)
            return
        try:
            info = tar.gettarinfo(str(source), arcname=arcname)
        except FileNotFoundError:
            return      # a writer replaced or removed it since it was listed
        if info.issym() or info.islnk():
            return
        if info.isdir():
            tar.addfile(info)
            for child in sorted(source.iterdir()):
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
        snapshot = holding / "snapshot.db"
        try:
            copied = _snapshot_sqlite(source, snapshot)
            if copied and arcname == _HARNESS_USAGE:
                _leave_out_sessions(snapshot, private_sessions)
            _add_file(tar, snapshot if copied else source, info)
        except FileNotFoundError:
            pass
        finally:
            remove_file(snapshot)

    def _write_archive(handle) -> None:
        with tarfile.open(fileobj=handle, mode="w:gz", compresslevel=COMPRESS_LEVEL) as tar:
            for name in _entries_to_archive(state, include_credentials):
                _add_path(tar, deep_directory(state / name), name)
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

    if meter is not None:
        meter.begin("writing", _size_to_archive(state, _entries_to_archive(state, include_credentials)))
    with _holding_folder(state) as holding:
        _private_atomic_write(target, _write_archive, root=state)
    from openprogram.host._platform.filesystem import restrict_to_user

    restrict_to_user(target)
    return target


def _archive_summary(path: Path, meter: Meter | None = None) -> tuple[int, list[str]]:
    """Return (member count, sorted top-level names). Raises on unreadable."""
    with open(path, "rb") as handle, tarfile.open(
        fileobj=handle if meter is None else meter.reading(handle), mode="r:gz"
    ) as tar:
        if meter is not None:
            meter.begin("checking", path.stat().st_size)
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
    zh = "未能写入恢复的文件，已还原之前的内容"


def _refused(text: str, zh: str) -> tarfile.TarError:
    """Why an archive is not restored, with the Chinese beside the English."""
    error = tarfile.TarError(text)
    error.zh = zh
    return error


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
    """Hold target writer locks in one stable order for a restore transaction.

    A conversation has a lock of its own, which its record takes; what lies
    beside a record is written by a turn, and none runs during a restore.
    """

    from openprogram.state.files.private import _private_file_lock

    with ExitStack() as stack:
        for relative in sorted(set(relative_paths)):
            if _conversation_member(relative) is not None:
                continue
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

    def record(self, relative: str, previous: Path | None, *, flush: bool = True) -> None:
        """Note what was there. Nothing is published before a note that was flushed."""
        self.entries.append(
            {
                "relative_path": relative,
                "previous": (
                    previous.relative_to(self.state).as_posix() if previous else None
                ),
                "existed": previous is not None,
            }
        )
        if flush:
            self._flush(complete=False)

    def preserve(self, relative: str, target: Path) -> Path | None:
        """Copy the current bytes aside so the publish can be reversed."""

        if _is_record(relative) and target.exists():
            from openprogram.state.store.record import Damaged, NeedsNewer, Record, copy

            previous = self.backup_dir / f"{len(self.entries):08d}.previous"
            record = Record(target.parent)
            try:
                copy(record, previous)      # with what is only in its journal
                return previous
            except (Damaged, NeedsNewer):
                pass
            finally:
                record.close()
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


@contextmanager
def _record_lock(state: Path, relative: str):
    """Hold the lock of a conversation whose record is replaced, without the journal of the one that was there."""
    if not _is_record(relative):
        yield
        return
    from openprogram.state.store.record.database import taking_place

    target = state / relative
    with taking_place(target):
        for beside in ("-wal", "-shm"):
            remove_file(target.with_name(target.name + beside))
        yield


def _reverse(state: Path, entries: list[dict]) -> None:
    if _RESTORE_DIR_FD_CAPABLE:
        for entry in entries:       # nothing is changed before every path was looked at
            _close_prepared(_prepare_recovery_entries(state, [entry]))
        for entry in reversed(entries):
            with _record_lock(state, entry["relative_path"]):
                _reverse_one(state, entry)
    else:
        _reverse_without_dir_fd(state, entries)
    for entry in entries:
        # The files of a conversation that was not there: they are not noted, and nobody names them.
        if not entry["existed"] and _is_record(entry["relative_path"]):
            remove_tree((state / entry["relative_path"]).parent / "files", ignore_errors=True)


def _reverse_one(state: Path, entry: dict) -> None:
    prepared = _prepare_recovery_entries(state, [entry])
    try:
        for target_parent, target_name, existed, source in prepared:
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
        _close_prepared(prepared)


def _close_prepared(prepared: list[tuple[int, str, bool, int | None]]) -> None:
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
    prepared: list[tuple[Path, bool, Path | None, str]] = []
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
            prepared.append((target, entry["existed"], previous, entry["relative_path"]))
    except (OSError, _UnsafeRecoveryPath) as exc:
        raise _UnsafeRecoveryPath from exc

    for target, existed, previous, relative in reversed(prepared):
        with _record_lock(state, relative):
            if existed:
                assert previous is not None
                _restore_path_source(previous, target, root=state)
                continue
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


def _publish_restored(target: Path, payload: bytes | Path, *, root: Path) -> None:
    """Publish one validated member, its bytes or the staged file, through the shared private writer."""

    from openprogram.state.files.private import _private_atomic_write

    if isinstance(payload, bytes):
        _private_atomic_write(target, lambda handle: handle.write(payload), root=root)
        return
    relative = target.relative_to(root).as_posix()
    if _is_record(relative):
        from openprogram.state.store.record import put_in_place

        put_in_place(payload, target)       # in its lock, and without the journal of the one before
        return
    if _conversation_member(relative) is not None:
        os.chmod(payload, 0o600)
        replace_file(payload, target)
        return
    with open(payload, "rb") as source:
        _private_atomic_write(target, lambda handle: shutil.copyfileobj(source, handle, 1 << 20), root=root)


#: What is noted in one flush of the journal and then published. A flush writes all notes again.
_PUBLISHED_AT_ONCE = 256


def _index_restored(state: Path, relatives: list[str]) -> None:
    """Have the lists and the search read the restored conversations.

    One the owner had deleted is no longer marked as such. The Worker does all
    of it when it starts too, so a failure costs nothing.
    """
    from openprogram.state.store.record import Record, StoreError, finish_deletions
    from openprogram.state.store.session.session_store import SessionStore

    names = {PurePath(relative).parts[1] for relative in relatives if _is_record(relative)}
    if not names:
        return
    try:
        finish_deletions(state / "conversations")
        store = SessionStore(state / "projects")
        try:
            index = store.get_search_index()
            for name in sorted(names):
                record = Record(state / "conversations" / name)
                try:
                    index.forget(record.session_id)     # what it has may be newer than the record now
                    store.catalog.compare([record.session_id])
                except StoreError:      # a damaged one was archived as it was
                    _log.warning("the restored conversation %s cannot be read", name, exc_info=True)
                finally:
                    record.close()
        finally:
            store.close()
    except Exception:  # noqa: BLE001 - as said above
        _log.warning("restored conversations are not in the lists yet", exc_info=True)


def _stage(staged_file: Path, blocks: Iterable[bytes]) -> None:
    """Write one member beside the state directory and flush it."""
    descriptor = _staging_open(
        staged_file,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | O_BINARY,
        0o600,
    )
    try:
        for payload in blocks:
            written = 0
            while written < len(payload):
                count = _staging_write(descriptor, payload[written:])
                if count <= 0:
                    raise OSError("restore staging write made no progress")
                written += count
        _staging_fsync(descriptor)
    finally:
        os.close(descriptor)


def restore_archive(
    archive: Path, state: Path, *, _lock_held: bool = False, on_published: Callable[[], object] = lambda: None
) -> list[str]:
    """Validate an archive completely, then publish it or change nothing.

    Every member is extracted into a staging directory beside the state
    root — same filesystem, so publication is a rename — and validated
    there: containment, member type, registered-secret JSON shape, and
    manifest presence. Only once the whole archive passes does anything
    become visible, and each publish is journalled so a mid-restore
    failure reverses the targets already written. ``on_published`` is
    called once everything is in place, before the lists are read again.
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
            return restore_archive(archive, state, _lock_held=True, on_published=on_published)
    recover_interrupted_restore(state, _lock_held=True)
    # Document history and file recovery are archived from below 260
    # characters on Windows, and the writers add to a name.
    state = deep_directory(state)

    # A record and a conversation's files are moved from here to where they stay.
    staging = make_staging_directory(state.parent, ".restore-staging-")
    try:
        from openprogram.host._platform.filesystem import restrict_directory_to_user

        restrict_directory_to_user(staging)
        if os.stat(staging).st_dev != os.stat(state).st_dev:
            raise OSError("restore staging is not on the state filesystem")
        with tarfile.open(archive, "r:gz") as tar:
            members = tar.getmembers()
            member_names = [member.name for member in members]
            if len(member_names) != len(set(member_names)):
                raise _refused("duplicate member name in archive", "备份文件中有重复的成员名称")
            names = set(member_names)
            if _MANIFEST_NAME not in names:
                raise _refused("archive has no manifest; refusing to restore", "备份文件没有清单，不能恢复")
            manifest_source = tar.extractfile(_MANIFEST_NAME)
            if manifest_source is None:
                raise _refused("archive manifest cannot be read", "无法读取备份文件的清单")
            try:
                manifest = json.loads(manifest_source.read())
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise _refused("archive manifest is not valid JSON", "备份文件的清单不是有效的 JSON") from exc
            if (
                not isinstance(manifest, dict)
                or type(manifest.get("format_version")) is not int
                or manifest.get("format_version") != 1
                or not isinstance(manifest.get("credential_opt_in"), bool)
            ):
                raise _refused("archive manifest has an unsupported schema", "不支持备份文件的清单格式")
            credential_opt_in = manifest["credential_opt_in"]

            staged_files: list[tuple[str, Path, tuple]] = []
            for member in members:
                if member.name == _MANIFEST_NAME:
                    continue
                if member.issym() or member.islnk():
                    raise _refused(f"link member in archive: {member.name}", f"备份文件中有链接成员：{member.name}")
                target = (state / member.name).resolve()
                if not str(target).startswith(str(state) + os.sep):
                    raise _refused(f"unsafe path in archive: {member.name}", f"备份文件中有不安全的路径：{member.name}")
                if member.isdir():
                    continue
                if not member.isfile():
                    raise _refused(f"unsupported member type in archive: {member.name}",
                                   f"不支持备份文件中成员的类型：{member.name}")

                inventory = inventory_for_path(member.name)
                if _credential_tree_member(member.name) and not inventory:
                    raise _refused(f"credential inventory does not recognize: {member.name}",
                                   f"凭据清单中没有这个成员：{member.name}")
                if any(
                    entry.whole_file and entry.backup_policy == "never_backup"
                    for entry in inventory
                ):
                    continue
                source = tar.extractfile(member)
                if source is None:
                    raise _refused(f"cannot read archive member: {member.name}", f"无法读取备份文件中的成员：{member.name}")
                staged_file = staging / f"{len(staged_files):08d}.payload"
                if not inventory:
                    _stage(staged_file, iter(partial(source.read, 1 << 20), b""))
                else:
                    payload = source.read()
                    if not credential_opt_in:
                        safe_payload = backup_bytes(member.name, payload, include_credentials=False)
                        if safe_payload is None:
                            raise _refused(
                                "credential_opt_in does not authorize secret member: "
                                f"{member.name}",
                                f"备份的 credential_opt_in 不允许包含凭据成员：{member.name}",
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
                            raise _refused(
                                "credential_opt_in does not authorize secret fields: "
                                f"{member.name}",
                                f"备份的 credential_opt_in 不允许包含凭据字段：{member.name}",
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
                            raise _refused(
                                f"registered secret member is not valid JSON: "
                                f"{member.name}",
                                f"凭据成员不是有效的 JSON：{member.name}",
                            ) from exc
                    _stage(staged_file, (payload,))
                staged_files.append((member.name, staged_file, inventory))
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
                for begin in range(0, len(staged_files), _PUBLISHED_AT_ONCE):
                    batch = staged_files[begin:begin + _PUBLISHED_AT_ONCE]
                    for relative, _staged_file, _inventory in batch:
                        target = state / relative
                        from openprogram.state.files.private import _ensure_private_directory

                        _ensure_private_directory(target.parent, root=state)
                        if not _is_stored_file(relative):   # one more does no harm: the next sweep takes it
                            journal.record(relative, journal.preserve(relative, target), flush=False)
                    journal._flush(complete=False)
                    for relative, staged_file, inventory in batch:
                        target = state / relative
                        payload: bytes | Path = staged_file
                        if inventory:
                            payload = staged_file.read_bytes()
                            if all(not entry.whole_file for entry in inventory):
                                payload = preserve_local_secret_bytes(
                                    relative,
                                    payload,
                                    _read_private_bytes(target, root=state),
                                )
                        _publish_restored(target, payload, root=state)
                        if target.suffix.lower() in _SQLITE_SUFFIXES and _conversation_member(relative) is None:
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
        on_published()
        _index_restored(state, published)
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


def _private_conversation_sessions(folder: Path) -> set[str] | None:
    """For the record in ``folder`` of a private conversation, which no archive
    has: the outside agents' sessions its turns ran in (``agent:id``). None for
    any other conversation."""
    from openprogram.state.store.record import StoreError
    from openprogram.state.store.record import reading
    from openprogram.state.store.record.record import record_at, visit
    from openprogram.state.store.session.external_import.followed import SPACE

    def look(db):
        return set(reading.items(db, SPACE)) if reading.item(db, "field", "private") else None

    try:
        return visit(record_at(folder), look)
    except (StoreError, OSError):
        return None     # a damaged record is archived as it is


def _private_sessions_to_remove(state: Path) -> set[str]:
    """The sessions of private conversations that ended, which their agents still
    hold open (``private-chats.json`` of ``server_runtime/private_chats.py``)."""
    from openprogram.host._platform.filesystem import read_json_or_none

    noted = read_json_or_none(state / "private-chats.json")
    rows = noted.get("sessions") if isinstance(noted, dict) else None
    # A row is [agent, id, cwd, machine]; the last two can be absent.
    return {f"{row[0]}:{row[1]}" for row in rows or [] if isinstance(row, list) and len(row) >= 2}


def _leave_out_sessions(database: Path, sessions: set[str]) -> None:
    """Remove these sessions from an archive's copy of the outside agents' usage:
    a row holds the title and the first message. The counted calls stay."""
    if not sessions:
        return
    from openprogram.state.store.session.external_import.app_removals import TRASHED_AGENTS

    names = {agent: harness for harness, agent in TRASHED_AGENTS.items()}
    rows = [(names[agent], source_id) for agent, _, source_id in (key.partition(":") for key in sessions)
            if agent in names]
    conn = sqlite3.connect(str(database))
    try:
        conn.execute("PRAGMA secure_delete=ON")     # the bytes too, not only the row
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='sessions'").fetchone():
            with conn:
                conn.executemany("DELETE FROM sessions WHERE agent=? AND id=?", rows)
    finally:
        conn.close()


__all__ = [
    "INCLUDED",
    "CREDENTIAL_ENTRIES",
    "REGENERATED",
    "UnrecoverableRestoreJournalError",
    "RestoreBusyError",
    "RestoreRollbackCompletedError",
    "backups_dir",
    "create_backup",
    "recover_interrupted_restore",
    "restore_archive",
    "restore_journal_path",
]
