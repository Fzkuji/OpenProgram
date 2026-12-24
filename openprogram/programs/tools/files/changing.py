"""A change of files on this computer by the agent's tools: how it is read, written and recorded.

A tool reads a file with :func:`read_seen`, works out what it is to hold, and
hands both to :func:`carry_out`. A file is written only while it still holds
what the tool read, and what is recorded for Undo and for the next edit is
what was written: a save by the user in between stays, and one right after it
is not taken for the agent's.
"""
from __future__ import annotations

import logging
import os
import stat
from collections.abc import Callable, Collection
from dataclasses import dataclass

from openprogram.host._platform.filesystem import filesystem_path, replace_file, resolved_path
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
    respelled: str = ""         # The name the file has now, when ``path`` is that name in other letter case.
    publish: Callable[[], None] | None = None  # Writes ``after`` in another way than in place.


def file_named(path: str) -> str:
    """What every path of one file has in common. A link in place of the file is a file of its own."""
    folder, name = os.path.split(path)
    return file_key(os.path.join(resolved_path(folder), name))


def read_seen(path: str) -> bytes | None:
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


def as_bytes(path: str, text: str | bytes) -> bytes:
    """The bytes a file at ``path`` is to hold: a ``str`` is a text in UTF-8, as Windows PowerShell needs it."""
    try:
        return text if isinstance(text, bytes) else for_powershell(path, text).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise Refused(f"Error writing {path}: {exc}") from exc


def carry_out(changes: list[Change]) -> str:
    """Make every change, or none, and return what the syntax check found.

    All are prepared for Undo first, then written, then recorded. When one
    cannot be written, those before it are put back. ``Refused`` says why, and
    which files could not be put back.
    """
    prepared = _prepare([change.path for change in changes])
    undo: list[Change] = []
    try:
        for change in changes:
            back = _reverse(change)
            _write(change)
            undo.append(back)
    except Exception as exc:
        failed = changes[len(undo)]
        left = _put_back(changes, undo)
        _take_back(prepared, str(exc), [*left, failed.path] if isinstance(exc, PartlyWritten) else left)
        rest = "".join(f"\n{path} was changed and could not be put back." for path in left)
        raise Refused(f"Error writing {failed.path}: {type(exc).__name__}: {exc}{rest}") from exc
    return _record(changes)


def _prepare(paths: list[str]) -> dict[str, tuple | None]:
    """Prepare the undo of each file, or of none; what :func:`_take_back` takes back."""
    prepared: dict[str, tuple | None] = {}
    for path in paths:
        try:
            prepared[path] = checkpoint_before_edit(path)
        except Exception as exc:
            _take_back(prepared, str(exc))
            raise Refused(f"Error: mutation journal preparation failed for {path}: {exc}") from exc
    return prepared


def _take_back(prepared: dict[str, tuple | None], error: str, changed: Collection[str] = ()) -> None:
    """Leave the undo of these files as it was before :func:`_prepare`; those in ``changed`` stay marked as unfinished."""
    for path, attempt in reversed(prepared.items()):
        checkpoint_abort_edit(path, error, unwritten=None if path in changed else attempt)


def _write(change: Change) -> None:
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


def _reverse(change: Change) -> Change:
    """The change that gives the file, as it is now, what it holds and its access rights again."""
    path = change.respelled or change.path
    mode = None
    if change.before is not None and (change.after is None or change.mode is not None):
        mode = stat.S_IMODE(os.stat(filesystem_path(path)).st_mode)
    return Change(path, change.after, change.before, change.op, mode=mode, respelled=change.respelled and change.path)


def _put_back(changes: list[Change], undo: list[Change]) -> list[str]:
    """Take back the changes made so far; the paths where that failed, or that somebody changed since."""
    left = []
    for change, back in reversed(list(zip(changes, undo))):
        try:
            _write(back)
        except (OSError, ValueError):
            _log.warning("%s could not be put back", change.path, exc_info=True)
            left.append(change.path)
    return left


def _record(changes: list[Change]) -> str:
    from openprogram.runtime.events import emit_safe
    from . import _post_edit_sync

    problems, notes = [], []
    for change in changes:
        try:
            checkpoint_after_edit(change.path, change.op, after=change.after)
        except Exception as exc:
            problems.append(f"Error: mutation journal commit failed for {change.path}: {exc}")
        if change.after is not None:
            try:
                # The agent knows this content, so it can change the file again without reading it.
                read_tracking.mark_seen(change.path, change.after)
            except Exception:
                # The read baseline is bookkeeping; without it a later edit asks for a re-read.
                _log.debug("read baseline not recorded for %s", change.path, exc_info=True)
        for path, op in ((change.respelled, "delete"), (change.path, change.op)):
            if path:
                emit_safe("file.changed", "tool", {"path": path, "op": op})
                text = change.text if op != "delete" else None
                notes.append(_post_edit_sync.sync_after_file_mutation(path, op=op, content=text))
    if problems:
        raise Refused("\n".join(problems))
    return "\n".join(filter(None, notes))
