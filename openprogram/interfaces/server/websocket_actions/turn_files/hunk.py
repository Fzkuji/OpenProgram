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
import os
from pathlib import Path
from typing import Any, Iterable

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
    return "".join(lines[:found] + restored + lines[found + width:])


def _project_holding(target: Path) -> tuple[Any, Path] | None:
    """The innermost project on this computer the file is in, with its folder."""
    from openprogram.state.store.project.project_store import folder_is_here, list_projects

    rows = [(project, Path(project.path).expanduser().resolve())
            for project in list_projects() if project.path and folder_is_here(project)]
    return max((row for row in rows if target.is_relative_to(row[1])),
               key=lambda row: len(row[1].parts), default=None)


def revert_review_hunk(session_id: str, path: str, hunk: dict, idempotency_key: str | None,
                       folders: Iterable[Path] = ()) -> dict:
    """Write the reverted file through its project's document history: the
    conversation's project, or for a file in another of its ``folders`` the
    project that holds it."""
    old, new = hunk.get("old_lines"), hunk.get("new_lines")
    new_start, final_newline = hunk.get("new_start"), hunk.get("final_newline")
    if (not _valid_side(old) or not _valid_side(new) or not isinstance(new_start, int) or new_start < 0
            or final_newline not in (None, "added", "removed")):
        return {"status": "error", "error_code": "INVALID_REQUEST", "error": "invalid hunk"}
    from openprogram.state.store.project.project_store import (
        DEFAULT_PROJECT_ID, folder_is_here, get_project, project_for_session,
    )
    project = project_for_session(session_id) or get_project(DEFAULT_PROJECT_ID)
    if project is None or not project.path:
        return {"status": "error", "error_code": "OUTSIDE_PROJECT", "error": "the session has no project folder"}
    if not folder_is_here(project):
        return {"status": "error", "error_code": "OUTSIDE_PROJECT",
                "error": "the project folder is on another machine"}
    root = Path(project.path).expanduser().resolve()
    target = Path(path).resolve()
    if not target.is_relative_to(root) and any(target.is_relative_to(folder) for folder in folders):
        project, root = _project_holding(target) or (project, root)
    if not target.is_relative_to(root) or target == root:
        return {"status": "error", "error_code": "OUTSIDE_PROJECT", "error": "the file is outside the project folder"}
    try:
        if target.stat().st_size > _MAX_FILE_BYTES:
            return {"status": "error", "error_code": "TOO_LARGE", "error": "the file is too large to edit"}
        raw = target.read_bytes()
    except FileNotFoundError:
        return {"status": "conflict", "error_code": "CONFLICT", "error": "the file no longer exists"}
    except OSError as exc:
        return {"status": "error", "error_code": "UNAVAILABLE", "error": f"{type(exc).__name__}: {exc}"}
    if b"\0" in raw[:8192]:
        return {"status": "error", "error_code": "BINARY", "error": "binary files cannot be edited"}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"status": "error", "error_code": "BINARY", "error": "the file is not UTF-8 text"}
    reverted = reverse_hunk(text, old, new, new_start, final_newline)
    if reverted is None:
        return {"status": "conflict", "error_code": "CONFLICT", "error": "the file no longer matches this change"}
    from ..files.mutations import _write_file
    result = _write_file(
        project.id, os.path.relpath(target, root), reverted, None,
        expected_revision=hashlib.sha256(raw).hexdigest(),
        idempotency_key=idempotency_key, editor_id="review-hunk",
    )
    if result.get("conflict"):
        return {"status": "conflict", "error_code": "CONFLICT", "error": "the file changed while reverting"}
    if result.get("ok"):
        return {"status": "ready", "revision": result.get("revision")}
    return {"status": "error", "error_code": result.get("error_code") or "UNAVAILABLE",
            "error": result.get("error") or "the file could not be written"}
