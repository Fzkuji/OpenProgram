"""Revert one hunk of a Review diff in the working file.

The client sends the hunk as the Review pane shows it: the old side
(context and removed lines) and the new side (context and added lines).
The server finds the new side in the file as it is now, nearest the line
the diff names, swaps in the old side and publishes the result through
the project's document history with the bytes it read as the baseline, so
a file that changes in between is a conflict rather than a lost edit.
A hunk whose new side is no longer in the file is a conflict too.
``final_newline`` says what the hunk did to the newline that ends the
file, "added" or "removed"; without it the hunk left that alone.
"""
from __future__ import annotations

import hashlib
import io
import posixpath
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterable

from openprogram.host.machines.remote import TooLarge
from openprogram.state.files.text_encoding import UndecodableText, UnwritableText, holds_text
from openprogram.state.store.document_history import DocumentHistory, DocumentHistoryError

from .diff_shared import _reviewed

_MAX_HUNK_LINES = 5000
_MAX_FILE_BYTES = 5_000_000


def _valid_side(lines) -> bool:
    return (
        isinstance(lines, list)
        and len(lines) <= _MAX_HUNK_LINES
        and all(isinstance(line, str) and "\n" not in line for line in lines)
    )


def reverse_hunk(
    text: str, old: list[str], new: list[str], new_start: int, final_newline: str | None = None,
) -> str | None:
    """``text`` with the hunk's new side put back to its old side.

    The new side is matched line by line at the place nearest ``new_start``
    (1-based, as in the ``@@`` header). Returns None when the new side is not
    in the text.
    """
    reverted = _reversed(text, old, new, new_start, final_newline)
    return None if reverted is None else reverted[0]


def _reversed(
    text: str, old: list[str], new: list[str], new_start: int, final_newline: str | None,
) -> tuple[str, int] | None:
    """:func:`reverse_hunk`, with the index of the line where the old side now starts."""
    # Only a newline ends a line, as in the diff the hunk comes from.
    lines = list(io.StringIO(text))
    # The CR of a CRLF line is part of the line the pane shows, except in a
    # file whose line ends Git converts: there only the file has it.
    shown = [line.removesuffix("\n") for line in lines]
    converted = [line.removesuffix("\r\n").removesuffix("\n") for line in lines]
    width = len(new)
    # An empty new side sits after line ``new_start`` (unified diff rule).
    expected = new_start if width == 0 else new_start - 1
    expected = min(max(expected, 0), len(lines))
    found = None
    for distance in range(len(lines) + 1):
        for at in (expected - distance, expected + distance) if distance else (expected,):
            if 0 <= at <= len(lines) - width and new in (shown[at:at + width], converted[at:at + width]):
                found = at
                break
        if found is not None:
            break
    if found is None:
        return None
    if shown[found:found + width] == new:
        restored = [f"{line}\n" for line in old]
    else:
        restored = [line.removesuffix("\r") + "\r\n" for line in old]
    # Only the file's last line can be without a newline.
    if old and found + width == len(lines) and (
        final_newline == "added" or (final_newline is None and width and not lines[-1].endswith("\n"))
    ):
        restored[-1] = old[-1]
    return "".join(lines[:found] + restored + lines[found + width:]), found


def _undo(text: str, at: int, old: list[str], new: list[str], final_newline: str | None) -> dict:
    """The hunk that takes a revert back, for a file that still is ``text``: its two sides change places."""
    return {
        # An empty side sits after the line named (unified diff rule).
        "old_lines": new, "new_lines": old, "new_start": at + 1 if old else at,
        "final_newline": {"added": "removed", "removed": "added"}.get(final_newline or ""),
        "text_digest": hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest(),
    }


def _project_holding(target: Path) -> tuple[Any, Path] | None:
    """The innermost project on this computer the file is in, with its folder."""
    from openprogram.state.store.project.project_store import folder_is_here, list_projects

    rows = [(project, Path(project.path).expanduser().resolve())
            for project in list_projects() if project.path and folder_is_here(project)]
    return max((row for row in rows if target.is_relative_to(row[1])),
               key=lambda row: len(row[1].parts), default=None)


def _reverted(read: Callable[[], bytes], save: Callable[[bytes, str], dict],
              reverse: Callable[[str], tuple[str, dict] | None]) -> dict:
    """The answer for a file, here or on a machine, after ``reverse`` changed its text and ``save`` wrote the
    new bytes if the file still has the version that was read, or raised DocumentHistoryError."""
    try:
        raw = read()
    except FileNotFoundError:
        return {"status": "conflict", "error_code": "CONFLICT", "error": "the file no longer exists"}
    except TooLarge:
        return {"status": "error", "error_code": "TOO_LARGE", "error": "the file is too large to edit"}
    except OSError as exc:
        return {"status": "error", "error_code": "UNAVAILABLE", "error": f"{type(exc).__name__}: {exc}"}
    if not holds_text(raw):
        return {"status": "error", "error_code": "BINARY", "error": "binary files cannot be edited"}
    try:
        before = _reviewed(raw)
        reverted = reverse(before.text)
        if reverted is None:
            return {"status": "conflict", "error_code": "CONFLICT", "error": "the file no longer matches this change"}
        after = before.encoded(reverted[0])
    except (UndecodableText, UnwritableText) as exc:
        return {"status": "error", "error_code": "NOT_STORABLE", "error": f"the file {exc}"}
    try:
        result = save(after if isinstance(after, bytes) else after.encode("utf-8"), hashlib.sha256(raw).hexdigest())
    except DocumentHistoryError as exc:
        if exc.code == "CONFLICT":
            return {"status": "conflict", "error_code": "CONFLICT", "error": "the file changed while reverting"}
        return {"status": "error", "error_code": exc.code, "error": str(exc)}
    except (OSError, RuntimeError, ValueError):
        return {"status": "error", "error_code": "RECOVERY_REQUIRED",
                "error": "document publication could not be confirmed"}
    if result.get("conflict"):
        return {"status": "conflict", "error_code": "CONFLICT", "error": "the file changed while reverting"}
    if result.get("ok"):
        return {"status": "ready", "revision": result.get("revision"), "undo": reverted[1]}
    return {"status": "error", "error_code": result.get("error_code") or "UNAVAILABLE",
            "error": result.get("error") or "the file could not be written"}


def _revert_on_machine(session_id: str, project: Any, path: str, folders: Iterable[Any],
                       reverse: Callable[[str], tuple[str, dict] | None]) -> dict:
    """:func:`revert_review_hunk` for a file on the machine that keeps the project's folder."""
    from ..files import remote
    from .machine_folder import MachineFolder, project_folder

    if path.startswith("machine://"):
        machine_id, _, rest = path.removeprefix("machine://").partition("/")
        path = f"/{rest}" if machine_id == project.machine_id else ""
    root = project_folder(session_id)
    # Without the ``..`` a name could lead out of the folder with.
    target = MachineFolder(posixpath.normpath(path or "/"))
    holding = next((folder for folder in (root, *folders)
                    if isinstance(folder, MachineFolder) and target != folder and target.is_relative_to(folder)), None)
    if root is None or holding is None:
        return {"status": "error", "error_code": "OUTSIDE_PROJECT", "error": "the file is outside the project folder"}
    there = remote.Remote(replace(project, path=str(holding)), root.fs)
    name = str(target.relative_to(holding))
    return _reverted(lambda: remote.content(there, name)[0],
                     lambda raw, revision: remote.replace(there, name, raw, revision), reverse)


def revert_review_hunk(session_id: str, path: str, hunk: dict, idempotency_key: str | None,
                       folders: Iterable[Path] = ()) -> dict:
    """Write the reverted file through its project's document history: the
    conversation's project, or for a file in another of its ``folders`` the
    project that holds it. The answer's ``undo`` is the hunk that takes the
    revert back; one that names a ``text_digest`` applies to that text only."""
    old, new = hunk.get("old_lines"), hunk.get("new_lines")
    new_start, final_newline = hunk.get("new_start"), hunk.get("final_newline")
    if (not _valid_side(old) or not _valid_side(new) or not isinstance(new_start, int) or new_start < 0
            or final_newline not in (None, "added", "removed")):
        return {"status": "error", "error_code": "INVALID_REQUEST", "error": "invalid hunk"}
    digest = hunk.get("text_digest")

    def reverse(text: str) -> tuple[str, dict] | None:
        if digest and hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest() != digest:
            return None
        found = _reversed(text, old, new, new_start, final_newline)
        return None if found is None else (found[0], _undo(*found, old, new, final_newline))

    from openprogram.state.store.project.project_store import (
        DEFAULT_PROJECT_ID, folder_is_here, get_project, project_for_session,
    )
    project = project_for_session(session_id) or get_project(DEFAULT_PROJECT_ID)
    if project is None or not project.path:
        return {"status": "error", "error_code": "OUTSIDE_PROJECT", "error": "the session has no project folder"}
    if not folder_is_here(project):
        return _revert_on_machine(session_id, project, path, folders, reverse)
    root = Path(project.path).expanduser().resolve()
    target = Path(path).resolve()
    if not target.is_relative_to(root) and any(target.is_relative_to(folder) for folder in folders):
        project, root = _project_holding(target) or (project, root)
    if not target.is_relative_to(root) or target == root:
        return {"status": "error", "error_code": "OUTSIDE_PROJECT", "error": "the file is outside the project folder"}

    def read() -> bytes:
        if target.stat().st_size > _MAX_FILE_BYTES:
            raise TooLarge(target)
        return target.read_bytes()

    return _reverted(read, lambda raw, revision: DocumentHistory().publish(
        project.id, target.relative_to(root).as_posix(), raw, baseline_revision=revision,
        idempotency_key=idempotency_key, editor_id="review-hunk"), reverse)
