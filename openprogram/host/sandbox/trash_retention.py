"""How long recoverable deletions are kept, and how much of them.

A run folder (``trash/<owner>/<run>``, or ``trash/containers/<name>/<owner>/<run>``
for a Docker container) goes as a whole: once nothing was written to it for
``execution.trash_retention_days`` days, and while the trash holds more than
``execution.trash_max_mb``: first a run that alone holds more, then the oldest.
The size never removes a run something was written to in the last 24 hours, and
the run starting now is never removed. ``trash/sessions`` holds no runs: the third-party harness sessions
there stay until the user empties their trash, and do not count towards the
size. Claude Code keeps its checkpoints the same way (``cleanupPeriodDays``,
30 days by default); an operating system's trash adds the size bound.

Pruning runs when a run's trash is prepared, at most once an hour (the
``.pruned`` stamp), and on ``openprogram trash clean``. A machine reached over
SSH prunes its own trash by age in the command prelude
(``remote_delete``).
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

from openprogram.host._platform.filesystem import deep_directory, remove_tree
from openprogram.host.sandbox.windows_entries import is_junction

_log = logging.getLogger(__name__)

STAMP = ".pruned"
INTERVAL_SECONDS = 3600.0
#: Whatever its size, a deletion can be taken back this long.
KEPT_SECONDS = 86400.0


@dataclass(frozen=True)
class Policy:
    max_age_days: float
    max_bytes: int

    @classmethod
    def from_settings(cls) -> "Policy":
        from openprogram.state.settings import setting_value

        days = setting_value("execution.trash_retention_days")
        megabytes = setting_value("execution.trash_max_mb")
        return cls(max_age_days=float(days or 0), max_bytes=int(megabytes or 0) * 1024 * 1024)


def _last_written(run: Path) -> float:
    newest = 0.0
    for path in (run, run / "manifest.jsonl", run / "pending", run / "origin.json"):
        try:
            newest = max(newest, path.lstat().st_mtime)
        except OSError:
            continue
    return newest


def _size(run: Path) -> int:
    total = 0
    for folder, dirs, files in os.walk(deep_directory(run)):
        # os.walk would go on where a junction points, which is not in the trash.
        dirs[:] = [name for name in dirs if not is_junction(os.path.join(folder, name))]
        for name in files:
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except OSError:
                continue
    return total


def _runs(base: Path) -> list[Path]:
    from openprogram.host.sandbox.recoverable_delete import CONTAINERS_DIR, SESSIONS_DIR

    runs: list[Path] = []
    for owner in _folders(base):
        if owner.name == SESSIONS_DIR:
            continue
        if owner.name == CONTAINERS_DIR:
            for container in _folders(owner):
                for container_owner in _folders(container):
                    runs.extend(_folders(container_owner))
        else:
            runs.extend(_folders(owner))
    return runs


def runs(base: Path) -> list[Path]:
    """The run folders the trash holds now."""
    return _runs(deep_directory(base))


def _folders(path: Path) -> list[Path]:
    try:
        return [child for child in path.iterdir()
                if child.is_dir() and not child.is_symlink() and not child.name.startswith(".")]
    except OSError:
        return []


def prune(base: Path, policy: Policy, *, keep: Path | None = None,
          now: float | None = None) -> list[Path]:
    """Remove the run folders the policy no longer keeps; return them."""
    now = time.time() if now is None else now
    root = deep_directory(base)
    keep_path = os.path.abspath(deep_directory(keep)) if keep is not None else None
    runs = [(run, _last_written(run)) for run in _runs(root)
            if os.path.abspath(run) != keep_path]
    removed: list[Path] = []

    def remove(run: Path) -> None:
        # A container's run may hold files its root user wrote; what cannot
        # be removed from here stays for the next pass.
        remove_tree(run, ignore_errors=True)
        if not run.exists():
            removed.append(run)

    if policy.max_age_days > 0:
        cutoff = now - policy.max_age_days * 86400
        for run, written in runs:
            if written < cutoff:
                remove(run)
    if policy.max_bytes > 0:
        # What has to stay does not count: older runs would go for it, and the trash would be as full.
        old = {run: written for run, written in runs if run not in removed and now - written >= KEPT_SECONDS}
        sizes = {run: _size(run) for run in old}
        total = sum(sizes.values())
        for run in sorted(old, key=lambda run: (sizes[run] <= policy.max_bytes, old[run])):
            if total <= policy.max_bytes:
                break
            remove(run)
            if run in removed:
                total -= sizes[run]
                _log.info("the trash was above its size limit: %s is deleted for good, %d bytes", run, sizes[run])
    return [base / run.relative_to(root) for run in removed]


def prune_if_due(base: Path, *, keep: Path | None = None) -> None:
    """Prune at most once per :data:`INTERVAL_SECONDS`."""
    stamp = base / STAMP
    try:
        if time.time() - stamp.stat().st_mtime < INTERVAL_SECONDS:
            return
    except OSError:
        pass
    try:
        base.mkdir(parents=True, exist_ok=True)
        stamp.touch()
    except OSError:
        return
    prune(base, Policy.from_settings(), keep=keep)


__all__ = ["INTERVAL_SECONDS", "KEPT_SECONDS", "Policy", "prune", "prune_if_due"]
