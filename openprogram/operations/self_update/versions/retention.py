"""What stays on disk under ``<root>``, and removing the rest.

Kept: ``current``, ``last_good``, ``previous_good``, the 5 most recent committed
versions, any version an unfinished or waiting update still needs, the version
an open App has loaded, any version whose start record moved in the last 10
minutes, and the frontend zips a kept version names. Of the versions no switch
ever committed the 3 newest stay, for 7 days. Of what builds leave for the next
one under ``toolchain/``, ``node_modules`` go after 3 days without use and
caches after 30. What an update that was cut off (a crash, a power loss) had
built so far goes after a day. Nothing is removed while an update holds the slot.
"""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
import errno
import logging
import os
from pathlib import Path
import subprocess
import time

from . import pointer as pointers
from . import store
from openprogram.host._platform.runtime_layout import Layout, valid_id
from openprogram.host._platform.served_version import needed_by_worker
from .removal import remove_tree
from openprogram.host._platform.filesystem import read_json_or_none
from openprogram.host._platform.process_ownership import run_with_deadline

_log = logging.getLogger(__name__)

KEEP_COMMITTED = 5
KEEP_CANDIDATES = 3
FAILED_CANDIDATE_SECONDS = 7 * 86400
ABORTED_WORK_SECONDS = 14 * 86400
# npm puts a set of ``node_modules`` (1.2 GB) back from its cache in seconds;
# what is gone from a cache has to be downloaded again.
TOOLCHAIN_SECONDS = 3 * 86400
CACHE_SECONDS = 30 * 86400
RECENT_ATTEMPT_SECONDS = 600
# No download or build takes this long, so nothing still works in such a folder.
CUT_OFF_SECONDS = 86400
_TERMINAL = frozenset({"succeeded", "aborted", "rolled_back", "needs_manual_recovery"})


@dataclass
class Plan:
    held: bool = False
    versions: list[str] = field(default_factory=list)
    bases: list[str] = field(default_factory=list)
    frontends: list[str] = field(default_factory=list)
    work: list[str] = field(default_factory=list)
    toolchain: list[str] = field(default_factory=list)  # Paths under ``toolchain/``.
    cut_off: list[str] = field(default_factory=list)  # Paths under ``<root>``.
    # What was decided and is still on disk after the pass, as paths under ``<root>``.
    remaining: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Updates:
    """What ``<state>/self-updates`` says about retention."""

    slot_held: bool
    pinned: frozenset[str]
    work_done: frozenset[str]
    work_aborted: dict[str, float]


def _read_json_object(path: Path) -> dict | None:
    value = read_json_or_none(path)
    return value if isinstance(value, dict) else None


def _named_by(request: dict) -> set[str]:
    return {name for name in (request.get("controller_version"), request.get("candidate_version"))
            if isinstance(name, str)}


def _queued(root: Path) -> set[str]:
    """Versions that requests waiting in line will need."""
    entries = (_read_json_object(root / "queue.json") or {}).get("entries")
    named: set[str] = set()
    for entry in entries if isinstance(entries, list) else ():
        request = entry.get("request") if isinstance(entry, dict) else None
        if isinstance(request, dict):
            named |= _named_by(request)
    return named


def _read_updates(state_dir: Path) -> _Updates:
    root = state_dir / "self-updates"
    done: set[str] = set()
    aborted: dict[str, float] = {}
    slot = False
    if not root.is_dir():
        return _Updates(False, frozenset(), frozenset(), {})
    pinned = _queued(root)
    for entry in root.iterdir():
        request = _read_json_object(entry / "request.json") if entry.is_dir() else None
        state = _read_json_object(entry / "state.json") if request is not None else None
        if request is None or state is None:
            continue
        phase = state.get("phase")
        task = request.get("task")
        if phase not in _TERMINAL:
            slot = True
            pinned |= _named_by(request)
            continue
        if not isinstance(task, str) or not valid_id(task):
            continue
        if phase == "succeeded":
            done.add(task)
        else:
            aborted[task] = max(aborted.get(task, 0.0), (entry / "state.json").stat().st_mtime)
    return _Updates(slot, frozenset(pinned), frozenset(done), aborted)


def _open_shell_version(layout: Layout) -> str | None:
    """The version whose main process an open App has loaded: it still reads files from there."""
    from openprogram.host._platform.processes import process_alive

    shell = _read_json_object(layout.root / "shell.json") or {}
    name = shell.get("versionId")
    return name if isinstance(name, str) and isinstance(shell.get("pid"), int) and process_alive(shell["pid"]) else None


def idle_toolchain(layout: Layout, *, now: float | None = None) -> list[str]:
    """What no build has used for a while, as paths under ``toolchain/``.

    A build sets the time of what it uses (``build._note_use``). ``build-home``
    is the exception: it goes 30 days after it was made, with the compiler
    caches inside it, and the next build makes another.
    """
    moment = time.time() if now is None else now
    idle = []
    for entry in (*layout.toolchain.glob("*"), *layout.toolchain.glob("cache/*")):
        name = entry.relative_to(layout.toolchain).as_posix()
        limit = CACHE_SECONDS if name.startswith(("cache/", "build-home")) else TOOLCHAIN_SECONDS
        if name != "cache" and moment - entry.lstat().st_mtime >= limit:
            idle.append(name)
    return sorted(idle)


def cut_off_folders(layout: Layout, *, now: float | None = None) -> list[str]:
    """Folders an update works in and removes at its end, still here a day later, as paths under ``<root>``."""
    moment = time.time() if now is None else now
    found = [
        *layout.versions.glob(".staging-*"), *layout.bases.glob(".staging-*"), *layout.root.glob(".fetch-*"),
        *layout.work.glob(".build-*"), *layout.work.glob(".frontend-*"),
    ]
    old = []
    for entry in found:
        with suppress(OSError):  # An update that ends just now removes its own.
            if moment - entry.lstat().st_mtime >= CUT_OFF_SECONDS:
                old.append(entry.relative_to(layout.root).as_posix())
    return sorted(old)


def plan(layout: Layout, state_dir: Path, *, now: float | None = None) -> Plan:
    """Decide what would go. Touches nothing."""
    moment = time.time() if now is None else now
    updates = _read_updates(Path(state_dir))
    if updates.slot_held:
        return Plan(held=True)
    try:
        current = pointers.read(layout)
    except pointers.PointerError:
        return Plan(held=True)  # Nothing can be judged without a pointer.
    manifests = store.list_versions(layout)
    committed = store.committed_versions(layout)
    if committed is None:
        return Plan(held=True)  # Unknown history: deleting could lose a good version.

    shell = _open_shell_version(layout)
    keep = {current.version, current.last_good, current.previous_good, *updates.pinned, *([shell] if shell else []),
            *needed_by_worker(layout)} - {""}
    keep.update(item["id"] for item in [m for m in manifests if m["id"] in committed][:KEEP_COMMITTED])
    for manifest in manifests:
        try:
            touched = layout.attempts(manifest["id"]).stat().st_mtime
        except OSError:
            continue
        if moment - touched < RECENT_ATTEMPT_SECONDS:
            keep.add(manifest["id"])

    result = Plan()
    candidates = [m["id"] for m in manifests if m["id"] not in committed and m["id"] not in keep]
    keep.update(name for name in candidates[:KEEP_CANDIDATES]
                if moment - layout.version(name).stat().st_mtime < FAILED_CANDIDATE_SECONDS)
    result.versions = [manifest["id"] for manifest in manifests if manifest["id"] not in keep]

    kept = [manifest for manifest in manifests if manifest["id"] in keep]
    used_bases = {manifest["base"] for manifest in kept} | {
        current.base, current.last_good_base, current.previous_good_base,
    }
    if layout.bases.is_dir():
        result.bases = sorted(
            entry.name for entry in layout.bases.iterdir()
            if not entry.name.startswith(".") and entry.is_dir() and entry.name not in used_bases
        )
    used_frontends = {f"{manifest.get('frontend_sha')}.zip" for manifest in kept}
    if layout.frontends.is_dir():
        result.frontends = sorted(
            entry.name for entry in layout.frontends.iterdir()
            if entry.suffix == ".zip" and entry.name not in used_frontends
        )
    if layout.work.is_dir():
        for entry in sorted(layout.work.iterdir()):
            aborted_at = updates.work_aborted.get(entry.name)
            if entry.name in updates.work_done or (
                aborted_at is not None and moment - aborted_at >= ABORTED_WORK_SECONDS
            ):
                result.work.append(entry.name)
    result.toolchain = idle_toolchain(layout, now=moment)
    result.cut_off = cut_off_folders(layout, now=moment)
    return result


def _discard(layout: Layout, path: Path) -> bool:
    """Rename into ``trash``, so a half-deleted tree is never read as a version; the sweep deletes it."""
    layout.trash.mkdir(parents=True, exist_ok=True)
    target = layout.trash / f"{path.name}.{os.getpid()}.{time.time_ns()}"
    try:
        os.replace(path, target)
    except FileNotFoundError:
        return True
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            return not remove_tree(path)
        return False  # On Windows a running process blocks this; the next pass retries.
    return True


def _sweep_trash(layout: Layout) -> list[str]:
    """Delete what is in ``trash``, this pass's and any earlier one's; return what would not go."""
    left: list[str] = []
    if layout.trash.is_dir():
        for entry in sorted(layout.trash.iterdir()):
            left += remove_tree(entry)
    return left


def _under_root(layout: Layout, paths: list[str]) -> list[str]:
    named = []
    for path in paths:
        try:
            named.append(Path(path).relative_to(layout.root).as_posix())
        except ValueError:
            named.append(Path(path).as_posix())
    return named


def clear_downloads(layout: Layout, state_dir: Path) -> tuple[int, int]:
    """Delete all of ``toolchain`` and what an earlier pass left in ``trash``; the bytes freed and how many
    entries stay. While an update holds the slot all of them stay: its build may be using them."""
    if not layout.root.is_dir():
        return 0, 0
    with store.build_lock(layout, wait=False) as acquired:
        return _clear_downloads(layout, state_dir, acquired)


def _clear_downloads(layout: Layout, state_dir: Path, acquired: bool) -> tuple[int, int]:
    from openprogram.host._platform.disk_space import bytes_below

    entries = [path for folder in (layout.toolchain, layout.trash) if folder.is_dir() for path in folder.iterdir()]
    if not entries:
        return 0, 0
    if not acquired or _read_updates(Path(state_dir)).slot_held:
        return 0, len(entries)
    freed = left = 0
    for path in entries:
        size = bytes_below(path)
        remove_tree(path)
        remains = os.path.lexists(path)
        freed += max(0, size - (bytes_below(path) if remains else 0))
        left += remains
    return freed, left


def _remove_work(layout: Layout, path: Path) -> bool:
    try:
        result = run_with_deadline(
            ["git", "-C", str(layout.repo), "worktree", "remove", "--force", str(path)],
            timeout=120,
        )
        removed = result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        removed = False
    if not removed:
        removed = _discard(layout, path)
        run_with_deadline(["git", "-C", str(layout.repo), "worktree", "prune"], timeout=60)
    return removed


def _let_go_of_work(path: Path) -> None:
    """The conversation that made the worktree goes back to its project folder: its next turn would make an active
    one again, and the next pass would remove it with what was edited there."""
    from openprogram.state.worktree.manager import get_manager
    from openprogram.state.worktree.store import active_at_path

    known = active_at_path(str(path))
    if known is not None:
        get_manager().keep_worktree(known.id)


def run(layout: Layout, state_dir: Path, *, now: float | None = None) -> Plan:
    """Remove what :func:`plan` decides, and finish any interrupted deletion.

    ``remaining`` on the result names what is still on disk: a tree a running
    process holds, or a file that stayed read-only or locked. The next pass
    tries those again.
    """
    if not layout.root.is_dir():
        return Plan(held=True)
    with store.build_lock(layout, wait=False) as acquired:
        if not acquired:
            return Plan(held=True)
        return _run_locked(layout, state_dir, now)


def _run_locked(layout: Layout, state_dir: Path, now: float | None) -> Plan:
    # An earlier plan can name a base or archive a new build has since reused.
    decided = plan(layout, state_dir, now=now)
    if decided.held:
        return decided
    blocked: list[str] = []
    for name in decided.versions:
        if not _discard(layout, layout.version(name)):
            blocked.append(str(layout.version(name)))
    for name in decided.bases:
        if not _discard(layout, layout.base(name)):
            blocked.append(str(layout.base(name)))
    for name in decided.toolchain:
        if not _discard(layout, layout.toolchain / name):
            blocked.append(str(layout.toolchain / name))
    for name in decided.cut_off:
        remove = _remove_work if name.startswith("work/.build-") else _discard
        if not remove(layout, layout.root / name):
            blocked.append(str(layout.root / name))
    for name in decided.frontends:
        try:
            (layout.frontends / name).unlink(missing_ok=True)
        except OSError:
            blocked.append(str(layout.frontends / name))
    for name in decided.work:
        if _remove_work(layout, layout.work / name):
            _let_go_of_work(layout.work / name)
        else:
            blocked.append(str(layout.work / name))
    decided.remaining = _under_root(layout, [*blocked, *_sweep_trash(layout)])
    if decided.remaining:
        _log.warning("retention left %d entries for the next pass: %s", len(decided.remaining),
                     ", ".join(decided.remaining[:5]))
    from ..trial.instance import prune_trials

    prune_trials(layout, now=now)
    return decided
