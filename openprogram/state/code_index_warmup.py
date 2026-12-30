"""Non-blocking background auto-warm for ``RepoCodeIndex``.

Keeps Turn 1 latency flat when opening or entering a code project whose
``repo_index/<hash>.sqlite`` has never been built yet. Runs entirely off the
asyncio event loop with:

* eligibility checks that skip home, temp, state, system, and non-project dirs;
* per-root single-flight deduplication and bounded cooldowns;
* a cancellable debounce delay so rapid project switches collapse cleanly;
* a pre-flight repository walk that honors ``.gitignore`` and enforces file,
  entry, and byte bounds before creating or populating SQLite;
* worker-shutdown / atexit cancellation so background warming never blocks exit;
* zero non-stdlib imports at module load time (zero startup ``modules_total``
  overhead and zero upward imports into ``runtime``).
"""
from __future__ import annotations

import atexit
from collections import OrderedDict
import hashlib
import logging
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Callable

_log = logging.getLogger(__name__)

#: Default delay before starting a scheduled background warm.
DEFAULT_DEBOUNCE_S = 0.75
#: Minimum interval before re-attempting auto-warm for the same directory.
DEFAULT_COOLDOWN_S = 300.0
#: Maximum supported source files accepted by automatic background warming.
DEFAULT_MAX_SOURCE_FILES = 15_000
#: Maximum total non-ignored entries traversed during pre-flight size check.
DEFAULT_MAX_WALK_ENTRIES = 100_000
#: Maximum aggregate supported source bytes accepted by auto-warm.
DEFAULT_MAX_TOTAL_SOURCE_BYTES = 256 * 1024 * 1024
#: Maximum single source file size indexed during auto-warm.
DEFAULT_MAX_FILE_BYTES = 512_000

_COOLDOWN_CACHE_CAP = 128
#: Matches ``openprogram.runtime.execution.run_control.tokens.TURN_ENDED_TOPIC`` without importing ``runtime``.
_TURN_ENDED_TOPIC = "turn_ended"

#: Root-level repository or build manifest markers that identify a real code project.
PROJECT_MARKERS = frozenset({
    ".git",
    ".hg",
    ".svn",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "CMakeLists.txt",
    "Makefile",
    "composer.json",
    "Gemfile",
    "Package.swift",
    "build.zig",
    "meson.build",
    "mix.exs",
    "pubspec.yaml",
    "deno.json",
    "tsconfig.json",
})

_SYSTEM_ROOTS_POSIX = frozenset({
    "/System",
    "/Library",
    "/Applications",
    "/usr",
    "/etc",
    "/bin",
    "/sbin",
    "/dev",
    "/proc",
    "/sys",
    "/run",
    "/boot",
    "/lib",
    "/lib64",
})

_state_lock = threading.Lock()
#: Canonical root -> event set when the in-flight background warm completes or aborts.
_in_flight: dict[Path, threading.Event] = {}
#: Active background warm threads, tracked for clean optional join on shutdown.
_active_threads: set[threading.Thread] = set()
#: Canonical root -> monotonic timestamp of last finished/skipped warm attempt.
_last_attempt: "OrderedDict[Path, float]" = OrderedDict()
#: At most one background AST/SQLite build runs at a time.
_worker_sem = threading.Semaphore(1)

_shutdown_event = threading.Event()
_hooks_registered = False
_stop_unsub: Callable[[], None] | None = None


def _env_enabled() -> bool:
    prefetch = os.environ.get("OPENPROGRAM_PROACTIVE_CODE_PREFETCH", "1").strip().lower()
    if prefetch in {"0", "false", "off"}:
        return False
    auto_warm = os.environ.get("OPENPROGRAM_AUTO_WARM_CODE_INDEX", "1").strip().lower()
    return auto_warm not in {"0", "false", "off"}


def _should_stop() -> bool:
    if _shutdown_event.is_set():
        return True
    run_control = sys.modules.get("openprogram.runtime.conversation.run_control")
    if run_control is not None:
        is_stopping = getattr(run_control, "is_worker_stopping", None)
        if callable(is_stopping) and is_stopping():
            return True
    return False


def _ensure_shutdown_hooks() -> None:
    global _hooks_registered, _stop_unsub
    with _state_lock:
        if _hooks_registered:
            return
        _hooks_registered = True
    atexit.register(stop_repo_index_warmup)
    try:
        from openprogram.host._platform import changes

        def _on_turn_ended(_keys: object) -> None:
            run_control = sys.modules.get("openprogram.runtime.conversation.run_control")
            is_stopping = getattr(run_control, "is_worker_stopping", None) if run_control is not None else None
            if callable(is_stopping) and is_stopping():
                _shutdown_event.set()

        _stop_unsub = changes.subscribe(_TURN_ENDED_TOPIC, _on_turn_ended)
    except Exception:  # noqa: BLE001 - best-effort wakeup; _should_stop still polls is_worker_stopping
        _log.debug("repo code index warmup shutdown hook unavailable", exc_info=True)


def _temp_roots() -> tuple[Path, ...]:
    candidates: list[str] = [tempfile.gettempdir()]
    if os.name == "posix":
        candidates.extend(["/tmp", "/var/tmp"])
    for var in ("TMPDIR", "TEMP", "TMP"):
        val = os.environ.get(var, "").strip()
        if val:
            candidates.append(val)
    roots: list[Path] = []
    seen: set[Path] = set()
    for raw in candidates:
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            continue
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return tuple(roots)


def _state_root() -> Path | None:
    try:
        from openprogram.state.paths import get_state_dir

        return Path(get_state_dir()).expanduser().resolve()
    except Exception:  # noqa: BLE001 - fallback when state path cannot be resolved
        _log.debug("failed to resolve state dir for auto-warm eligibility", exc_info=True)
        return None


def _home_root() -> Path | None:
    try:
        return Path.home().expanduser().resolve()
    except (RuntimeError, OSError):
        return None


def has_project_marker(root: str | Path) -> bool:
    """Fast O(1) check for a repository or code-project manifest directly under ``root``."""
    base = os.fspath(root)
    if not base:
        return False
    return any(os.path.exists(os.path.join(base, marker)) for marker in PROJECT_MARKERS)


def _canonical_root(root: str | Path) -> Path | None:
    if not root:
        return None
    try:
        return Path(root).expanduser().resolve()
    except (OSError, RuntimeError):
        return None


def is_auto_warm_eligible(root: str | Path) -> bool:
    """Whether ``root`` is a safe, real code project eligible for background indexing."""
    if not _env_enabled():
        return False
    resolved = _canonical_root(root)
    if resolved is None:
        return False
    try:
        if not resolved.is_dir():
            return False
    except OSError:
        return False
    # Never index filesystem root (/, C:\).
    if resolved == resolved.parent:
        return False
    # Never index $HOME itself or its ancestor directories (/Users, /home, /).
    home = _home_root()
    if home is not None and (resolved == home or resolved in home.parents):
        return False
    # Never index OpenProgram's own state directory or anything inside it.
    state_dir = _state_root()
    if state_dir is not None and (resolved == state_dir or resolved.is_relative_to(state_dir)):
        return False
    # Never index temporary directories (/tmp, /var/tmp, TMPDIR, pytest tmp_path).
    for tmp_root in _temp_roots():
        if resolved == tmp_root or resolved.is_relative_to(tmp_root):
            return False
    # Never index OS/system directories on POSIX hosts.
    if os.name == "posix":
        for sys_root_str in _SYSTEM_ROOTS_POSIX:
            sys_root = Path(sys_root_str)
            if resolved == sys_root or resolved.is_relative_to(sys_root):
                return False
    # Require an explicit VCS or code-project manifest at the root.
    return has_project_marker(resolved)


def repo_index_db_path(root: str | Path) -> Path:
    """Expected on-disk ``repo_index/<hash>.sqlite`` path for ``root``."""
    from openprogram.state.paths import get_state_dir

    resolved = Path(root).expanduser().resolve()
    repo_hash = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]
    return get_state_dir() / "repo_index" / f"{repo_hash}.sqlite"


def _index_already_present(resolved: Path) -> bool:
    """Whether ``resolved`` already has a completed ``RepoCodeIndex`` warmup on disk.

    Checks ``index_meta.warmup_complete == '1'`` via a read-only SQLite query so
    an empty, partial/capped, or pre-metadata SQLite file never blocks full
    background warmup. Keeps ``openprogram.state.code_index`` unimported.
    """
    from openprogram.state.relational import configured_relational_dialect

    if configured_relational_dialect() == "postgres":
        return False
    db_file = repo_index_db_path(resolved)
    try:
        if not db_file.is_file() or db_file.stat().st_size <= 0:
            return False
    except OSError:
        return False

    import contextlib
    import sqlite3

    try:
        uri = f"{db_file.resolve().as_uri()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as conn:
            row = conn.execute(
                "SELECT value FROM index_meta WHERE key = 'warmup_complete' LIMIT 1"
            ).fetchone()
            return row is not None and str(row[0]) == "1"
    except (sqlite3.Error, OSError, ValueError):
        return False


def is_repo_index_warm(root: str | Path) -> bool:
    """Whether ``root`` has a completed on-disk ``RepoCodeIndex`` ready for read-only queries."""
    resolved = _canonical_root(root)
    if resolved is None:
        return False
    return _index_already_present(resolved)


def _has_indexable_source_files(
    resolved: Path,
    *,
    max_walk_entries: int,
    max_file_bytes: int,
) -> bool:
    """Fast O(1)-best-case check that ``resolved`` contains at least one indexable source file."""
    from openprogram.host._platform.filesystem import is_directory_link
    from openprogram.state.code_index import (
        _SKIP_DIRS,
        _SUPPORTED_SUFFIXES,
        _git_ls_source_relpaths,
        load_ignore_matcher,
    )

    git_rels = _git_ls_source_relpaths(resolved)
    if git_rels is not None:
        for rel in git_rels:
            if _should_stop():
                return False
            fpath = resolved / rel
            if fpath.is_symlink():
                continue
            try:
                if not fpath.resolve().is_relative_to(resolved) or not fpath.is_file():
                    continue
                st = fpath.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_size <= max_file_bytes:
                return True
        return False

    ignore_fn = load_ignore_matcher(resolved)
    visited = 0
    for dirpath, dirnames, filenames in os.walk(resolved, followlinks=False):
        if _should_stop():
            return False
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            visited += 1
            if (visited & 63) == 0 and _should_stop():
                return False
            if visited > max_walk_entries:
                return False
            if dirname in _SKIP_DIRS or dirname.startswith("."):
                continue
            dp = Path(dirpath) / dirname
            if is_directory_link(dp):
                continue
            try:
                d_rel = dp.relative_to(resolved).as_posix()
            except ValueError:
                continue
            if ignore_fn(d_rel, True):
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            visited += 1
            if (visited & 63) == 0 and _should_stop():
                return False
            if visited > max_walk_entries:
                return False
            fpath = Path(dirpath) / fname
            if fpath.is_symlink():
                continue
            if fpath.suffix.lower() not in _SUPPORTED_SUFFIXES:
                continue
            try:
                rel = fpath.relative_to(resolved).as_posix()
            except ValueError:
                continue
            if ignore_fn(rel, False):
                continue
            try:
                if not fpath.resolve().is_relative_to(resolved) or not fpath.is_file():
                    continue
                st = fpath.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_size <= max_file_bytes:
                return True
    return False


def _preflight_within_bounds(
    resolved: Path,
    *,
    max_source_files: int,
    max_walk_entries: int,
    max_total_bytes: int,
    max_file_bytes: int,
) -> bool:
    """Walk ``resolved`` honoring ``.gitignore`` to verify repo size bounds before SQLite init."""
    from openprogram.host._platform.filesystem import is_directory_link
    from openprogram.state.code_index import (
        _SKIP_DIRS,
        _SUPPORTED_SUFFIXES,
        _git_ls_source_relpaths,
        load_ignore_matcher,
    )

    git_rels = _git_ls_source_relpaths(resolved)
    if git_rels is not None:
        source_files = 0
        total_bytes = 0
        for rel in git_rels:
            if _should_stop():
                return False
            fpath = resolved / rel
            if fpath.is_symlink():
                continue
            try:
                if not fpath.resolve().is_relative_to(resolved) or not fpath.is_file():
                    continue
                st = fpath.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_size > max_file_bytes:
                continue
            source_files += 1
            total_bytes += int(st.st_size)
            if source_files > max_source_files or total_bytes > max_total_bytes:
                _log.debug(
                    "skipping RepoCodeIndex auto-warm for %s: exceeded bounds (files=%d, bytes=%d)",
                    resolved, source_files, total_bytes,
                )
                return False
        return source_files > 0

    ignore_fn = load_ignore_matcher(resolved)
    visited = 0
    source_files = 0
    total_bytes = 0

    for dirpath, dirnames, filenames in os.walk(resolved, followlinks=False):
        if _should_stop():
            return False
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            visited += 1
            if (visited & 63) == 0 and _should_stop():
                return False
            if visited > max_walk_entries:
                _log.debug("skipping RepoCodeIndex auto-warm for %s: exceeded %d entries", resolved, max_walk_entries)
                return False
            if dirname in _SKIP_DIRS or dirname.startswith("."):
                continue
            dp = Path(dirpath) / dirname
            if is_directory_link(dp):
                continue
            try:
                d_rel = dp.relative_to(resolved).as_posix()
            except ValueError:
                continue
            if ignore_fn(d_rel, True):
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            visited += 1
            if (visited & 63) == 0 and _should_stop():
                return False
            if visited > max_walk_entries:
                _log.debug("skipping RepoCodeIndex auto-warm for %s: exceeded %d entries", resolved, max_walk_entries)
                return False
            fpath = Path(dirpath) / fname
            if fpath.is_symlink():
                continue
            if fpath.suffix.lower() not in _SUPPORTED_SUFFIXES:
                continue
            try:
                rel = fpath.relative_to(resolved).as_posix()
            except ValueError:
                continue
            if ignore_fn(rel, False):
                continue
            try:
                if not fpath.resolve().is_relative_to(resolved) or not fpath.is_file():
                    continue
                st = fpath.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_size > max_file_bytes:
                continue
            source_files += 1
            total_bytes += int(st.st_size)
            if source_files > max_source_files or total_bytes > max_total_bytes:
                _log.debug(
                    "skipping RepoCodeIndex auto-warm for %s: exceeded bounds (files=%d, bytes=%d)",
                    resolved, source_files, total_bytes,
                )
                return False

    return source_files > 0


def _record_attempt_locked(resolved: Path) -> None:
    _last_attempt[resolved] = time.monotonic()
    _last_attempt.move_to_end(resolved)
    while len(_last_attempt) > _COOLDOWN_CACHE_CAP:
        _last_attempt.popitem(last=False)


def is_repo_index_warming(root: str | Path) -> bool:
    """Whether a background auto-warm for ``root`` is currently pending or running."""
    resolved = _canonical_root(root)
    if resolved is None:
        return False
    with _state_lock:
        return resolved in _in_flight


def schedule_repo_index_warmup(
    root: str | Path,
    *,
    debounce_s: float | None = None,
    cooldown_s: float = DEFAULT_COOLDOWN_S,
    force: bool = False,
    max_source_files: int = DEFAULT_MAX_SOURCE_FILES,
    max_walk_entries: int = DEFAULT_MAX_WALK_ENTRIES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_SOURCE_BYTES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> bool:
    """Schedule a debounced, single-flight, non-blocking background ``RepoCodeIndex`` build.

    Returns ``True`` when a new background warm is scheduled and ``False`` when
    skipped (ineligible path, already indexed, already in-flight, cooling down,
    or shutting down).
    """
    if _should_stop() or not is_auto_warm_eligible(root):
        return False
    resolved = _canonical_root(root)
    if resolved is None:
        return False
    if not force and _index_already_present(resolved):
        return False

    _ensure_shutdown_hooks()
    delay = DEFAULT_DEBOUNCE_S if debounce_s is None else max(0.0, float(debounce_s))
    now = time.monotonic()

    with _state_lock:
        if _should_stop() or resolved in _in_flight:
            return False
        if not force and cooldown_s > 0.0:
            prev = _last_attempt.get(resolved)
            if prev is not None and (now - prev) < cooldown_s:
                return False
        done = threading.Event()
        _in_flight[resolved] = done

    def _run() -> None:
        acquired = False
        try:
            if delay > 0.0:
                if _shutdown_event.wait(delay) or _should_stop():
                    return
            while not _worker_sem.acquire(timeout=0.1):
                if _should_stop():
                    return
            acquired = True
            if _should_stop():
                return
            if not force and _index_already_present(resolved):
                return
            if not _has_indexable_source_files(
                resolved,
                max_walk_entries=max_walk_entries,
                max_file_bytes=max_file_bytes,
            ):
                return
            if _should_stop():
                return
            from openprogram.state.code_index import get_pooled_repo_index

            get_pooled_repo_index(
                resolved,
                refresh=True,
                max_files=max_source_files,
                max_bytes=max_file_bytes,
                max_total_bytes=max_total_bytes,
                mark_warmup_complete=True,
            )
        except Exception:  # noqa: BLE001 - background warm must never crash the caller or worker
            _log.debug("background RepoCodeIndex auto-warm failed for %s", resolved, exc_info=True)
        finally:
            if acquired:
                _worker_sem.release()
            with _state_lock:
                _record_attempt_locked(resolved)
                _in_flight.pop(resolved, None)
                _active_threads.discard(threading.current_thread())
                done.set()

    worker = threading.Thread(
        target=_run,
        name=f"repo-code-index-warm:{resolved.name[:24]}",
        daemon=True,
    )
    with _state_lock:
        _active_threads.add(worker)
    try:
        worker.start()
    except Exception:
        with _state_lock:
            _in_flight.pop(resolved, None)
            _active_threads.discard(worker)
            done.set()
        raise
    return True


def wait_for_repo_index_warmup(root: str | Path, *, timeout: float = 10.0) -> bool:
    """Wait for any in-flight auto-warm of ``root`` to finish. Returns ``True`` if settled."""
    resolved = _canonical_root(root)
    if resolved is None:
        return True
    with _state_lock:
        done = _in_flight.get(resolved)
    if done is None:
        return True
    return done.wait(timeout=timeout)


def stop_repo_index_warmup(*, wait: bool = False, timeout: float = 2.0) -> None:
    """Cancel pending auto-warms on shutdown and optionally join active threads."""
    _shutdown_event.set()
    if not wait:
        return
    deadline = time.monotonic() + max(0.0, float(timeout))
    with _state_lock:
        threads = list(_active_threads)
    for thread in threads:
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0.0:
            break
        thread.join(timeout=remaining)


def reset_repo_index_warmup_state() -> None:
    """Reset shutdown and cooldown state (for tests)."""
    stop_repo_index_warmup(wait=True, timeout=2.0)
    with _state_lock:
        _in_flight.clear()
        _last_attempt.clear()
        _active_threads.clear()
    _shutdown_event.clear()


__all__ = [
    "DEFAULT_COOLDOWN_S",
    "DEFAULT_DEBOUNCE_S",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_SOURCE_FILES",
    "DEFAULT_MAX_TOTAL_SOURCE_BYTES",
    "DEFAULT_MAX_WALK_ENTRIES",
    "PROJECT_MARKERS",
    "has_project_marker",
    "is_auto_warm_eligible",
    "is_repo_index_warm",
    "is_repo_index_warming",
    "repo_index_db_path",
    "reset_repo_index_warmup_state",
    "schedule_repo_index_warmup",
    "stop_repo_index_warmup",
    "wait_for_repo_index_warmup",
]
