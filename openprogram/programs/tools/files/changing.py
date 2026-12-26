"""A change of files by the agent's tools: how it is read, written and recorded.

A tool reads a file with ``read_seen`` of its place, works out what it is to
hold, and hands both to :func:`carry_out`. A file is written only while it
still holds what the tool read, and what is recorded for Undo and for the next
edit is what was written: a save by the user in between stays, and one right
after it is not taken for the agent's.

A place is where the files are: :class:`ThisComputer`, ``_remote.OnMachine``
for a project's machine, or ``_remote.OnPairedComputer``. It answers for what depends on that; everything else
is the same everywhere.
"""
from __future__ import annotations

import logging
import os
import stat
from collections.abc import Callable, Collection
from dataclasses import dataclass

from openprogram.host._platform.filesystem import (
    filesystem_path, past_max_path, renamed_by_windows, replace_file, resolved_path,
)
from openprogram.host.machines.remote import version
from openprogram.runtime.permissions.approvals.file_state import PartlyWritten, write_checked
from openprogram.state.files.text_encoding import for_powershell
from openprogram.state.store.snapshot import read_tracking
from openprogram.state.store.snapshot.checkpoint.helpers import (
    checkpoint_abort_edit,
    checkpoint_after_edit,
    checkpoint_before_edit,
)
from openprogram.state.store.snapshot.checkpoint.paths import file_key
from openprogram.state.worktree.path_resolve import resolve_path

_log = logging.getLogger(__name__)


class Refused(Exception):
    """Why a tool did not do its work, as the model is told."""


@dataclass
class Change:
    """One file: what it held when the tool read it, and what it is to hold. ``None`` stands for no file."""

    path: str
    before: bytes | None
    after: bytes | None
    op: str
    text: str | None = None     # Of ``after``, for the syntax check.
    mode: int | None = None     # The access rights the file is given, when they are not to stay as they are.
    had: int | None = None      # Those it had, when the change takes them; asked before the file changes.
    respelled: str = ""         # The name the file has now, when ``path`` is that name in other letter case.
    publish: Callable[[], None] | None = None  # Writes ``after`` in another way than in place.


class ThisComputer:
    """The files of this computer."""

    def locate(self, path: str, tool: str, *, creates: bool = False) -> tuple[str, str | None]:
        """The absolute path a tool is to change, and the warning for one outside the worktree."""
        from openprogram.host.sandbox import validate_write_path

        path, outside = resolve_path(path)
        if not os.path.isabs(path):
            raise Refused(f"Error: the path of a file must be absolute, got {path!r}")
        violation = validate_write_path(past_max_path(path))
        if violation:
            from openprogram.runtime.permissions import refusal
            raise refusal.sandbox(tool, violation)
        if creates and (renamed := renamed_by_windows(path)):
            raise Refused(f"Error: {renamed}")
        return path, outside

    def shown(self, path: str) -> str:
        """How an answer names the file."""
        return path

    def file_named(self, path: str) -> str:
        """What every path of one file has in common. A link in place of the file is a file of its own."""
        folder, name = os.path.split(path)
        return file_key(os.path.join(resolved_path(folder), name))

    def powershell_path(self, path: str) -> str:
        """The path, or nothing where Windows PowerShell does not read the file."""
        return path

    def taken(self, path: str) -> bool:
        return os.path.lexists(filesystem_path(path))

    def mode(self, path: str) -> int | None:
        """The access rights of the file, ``None`` when they are not known."""
        return stat.S_IMODE(os.stat(filesystem_path(path)).st_mode)

    def read_seen(self, path: str) -> bytes | None:
        """What the file at ``path`` holds, or ``None`` without one. ``Refused`` when the agent has not
        read that content: a change made from it would undo what somebody else wrote."""
        native = filesystem_path(path)
        try:
            if not stat.S_ISREG(os.stat(native).st_mode):
                raise Refused(f"Error: {path} is a directory or a device, not a file")
            with open(native, "rb") as stream:
                data = stream.read()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise Refused(f"Error reading {path}: {type(exc).__name__}: {exc}") from exc
        try:
            state = read_tracking.check_fresh(path, data)
        except Exception:
            # Fail open: a tracking failure must not block the change.
            _log.debug("freshness check unavailable for %s", path, exc_info=True)
            return data
        if state in (read_tracking.NEVER_READ, read_tracking.STALE):
            raise Refused(read_tracking.stale_message(path, state))
        return data

    def prepare(self, change: Change) -> tuple | None:
        """Prepare the undo of the change; what :meth:`take_back` gets as ``attempt``."""
        return checkpoint_before_edit(change.path)

    def take_back(self, change: Change, attempt: tuple | None, error: str) -> None:
        """The change was not made, and its undo is as it was before :meth:`prepare`. Without ``attempt``
        nobody knows what the file holds, and its undo stays, marked as unfinished."""
        checkpoint_abort_edit(change.path, error, unwritten=attempt)

    def write(self, change: Change) -> None:
        """Make the change while the file holds ``change.before``."""
        if change.before is None:
            os.makedirs(filesystem_path(os.path.dirname(change.path)), exist_ok=True)
        if change.publish is not None:
            change.publish()
            return
        write_checked(change.respelled or change.path, change.after, version(change.before))
        try:
            if change.mode is not None:
                os.chmod(filesystem_path(change.path), change.mode)
            if change.respelled:
                replace_file(change.respelled, change.path)
        except OSError as exc:
            raise PartlyWritten(str(exc)) from exc

    def record(self, change: Change) -> None:
        """Put the change that was made on the record for Undo."""
        checkpoint_after_edit(change.path, change.op, after=change.after)

    def mark_seen(self, path: str, data: bytes) -> None:
        read_tracking.mark_seen(path, data)

    def announce(self, path: str, op: str, text: str | None) -> str | None:
        """Tell the rest of the program about the change; what the syntax check of ``text`` found."""
        from openprogram.runtime.events import emit_safe
        from . import _post_edit_sync

        emit_safe("file.changed", "tool", {"path": path, "op": op})
        return _post_edit_sync.sync_after_file_mutation(path, op=op, content=text)


THIS_COMPUTER = ThisComputer()


def as_bytes(place, path: str, text: str | bytes) -> bytes:
    """The bytes a file at ``path`` is to hold: a ``str`` is a text in UTF-8, as Windows PowerShell needs it."""
    try:
        return text if isinstance(text, bytes) else for_powershell(place.powershell_path(path), text).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise Refused(f"Error writing {place.shown(path)}: {exc}") from exc


def carry_out(place, changes: list[Change]) -> str:
    """Make every change, or none, and return what the syntax check found.

    All are prepared for Undo first, then written, then recorded. When one
    cannot be written, those before it are put back. ``Refused`` says why, and
    which files could not be put back.
    """
    prepared = _prepare(place, changes)
    made: list[Change] = []
    try:
        for change in changes:
            if change.had is None and change.before is not None and (change.after is None or change.mode is not None):
                change.had = place.mode(change.respelled or change.path)
            place.write(change)
            made.append(change)
    except Exception as exc:
        failed = changes[len(made)]
        left = _put_back(place, made)
        _take_back(place, prepared, str(exc), left, failed.path if isinstance(exc, PartlyWritten) else "")
        rest = "".join(f"\n{place.shown(path)} was changed and could not be put back." for path in left)
        raise Refused(f"Error writing {place.shown(failed.path)}: {type(exc).__name__}: {exc}{rest}") from exc
    return _record(place, changes)


def _prepare(place, changes: list[Change]) -> list[tuple[Change, tuple | None]]:
    """Prepare the undo of each file, or of none; what :func:`_take_back` takes back."""
    prepared: list[tuple[Change, tuple | None]] = []
    for change in changes:
        try:
            prepared.append((change, place.prepare(change)))
        except Exception as exc:
            _take_back(place, prepared, str(exc))
            if isinstance(exc, Refused):
                raise
            raise Refused(f"Error: mutation journal preparation failed for {place.shown(change.path)}: {exc}") from exc
    return prepared


def _take_back(place, prepared: list[tuple[Change, tuple | None]], error: str,
               left: Collection[str] = (), partly: str = "") -> None:
    """Take back the undo of changes that were not made. A file ``left`` with its change is recorded with it."""
    for change, attempt in reversed(prepared):
        try:
            if change.path in left:
                place.record(change)
            else:
                place.take_back(change, None if change.path == partly else attempt, error)
        except Exception:
            # Its entry stays prepared, which counts as unfinished.
            _log.warning("the undo of %s was not brought up to date", change.path, exc_info=True)


def _reverse(change: Change) -> Change:
    """The change that gives the file what it held and its access rights again."""
    return Change(change.respelled or change.path, change.after, change.before, change.op,
                  mode=change.had, respelled=change.respelled and change.path)


def _put_back(place, made: list[Change]) -> list[str]:
    """Take back the changes made so far; the paths where that failed, or that somebody changed since."""
    left = []
    for change in reversed(made):
        try:
            place.write(_reverse(change))
        except (OSError, ValueError):
            _log.warning("%s could not be put back", change.path, exc_info=True)
            left.append(change.path)
    return left


def _record(place, changes: list[Change]) -> str:
    problems, notes = [], []
    for change in changes:
        try:
            place.record(change)
        except Exception as exc:
            problems.append(f"Error: mutation journal commit failed for {place.shown(change.path)}: {exc}")
        if change.after is not None:
            try:
                # The agent knows this content, so it can change the file again without reading it.
                place.mark_seen(change.path, change.after)
            except Exception:
                # The read baseline is bookkeeping; without it a later edit asks for a re-read.
                _log.debug("read baseline not recorded for %s", change.path, exc_info=True)
        for path, op in ((change.respelled, "delete"), (change.path, change.op)):
            if path:
                notes.append(place.announce(path, op, change.text if op != "delete" else None))
    if problems:
        raise Refused("\n".join(problems))
    return "\n".join(filter(None, notes))
