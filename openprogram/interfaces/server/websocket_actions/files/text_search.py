"""Text search in the files of a project, for the search of the Files panel.

It covers the files that the search for names covers
(``state.files.search_scope``) and runs what the ``grep`` tool runs
(``programs.tools.files.grep.matching_lines``), on this computer or on the
machine that keeps the project. The read policy of commands and tools does
not apply: the panel opens those files as well.
"""
from __future__ import annotations

import os
from collections.abc import Callable

from openprogram.host.cancellation import Cancelled, cancel_scope

from . import remote as _remote
from .query import _query_error, _query_ignored_path, _query_path
from .shared import _resolve

_MAX_LINES = 2_000


class _Superseded:
    """The cancel event of a search: set once a newer query of the same field arrived."""

    def __init__(self, superseded: Callable[[], bool]) -> None:
        self.is_set = superseded


def search_text(project_id: str, cmd: dict, superseded: Callable[[], bool]) -> dict:
    """``files``, each with its matching ``lines``, and what limits the answer.

    ``more`` says that only the first ``_MAX_LINES`` lines are listed,
    ``incomplete`` why files were left out: ``TIMEOUT``, ``UNREADABLE`` or
    ``TOO_LARGE``.
    """
    from openprogram.programs.tools.files.grep import SearchFailed, matching_lines

    path, problem = _query_path(cmd.get("path", ""))

    def refused(code: str, message: str) -> dict:
        return {**_query_error(project_id, path or "", code=code, message=message, kind="search"), "files": []}

    query = cmd.get("query")
    options = {name: cmd.get(name, False) for name in ("regex", "match_case", "include_ignored")}
    if problem:
        return refused("INVALID_REQUEST", problem)
    if not project_id:
        return refused("INVALID_REQUEST", "project_id is required")
    if _query_ignored_path(path or ""):
        return refused("INVALID_REQUEST", "path is ignored")
    if not isinstance(query, str) or not query.strip() or "\n" in query or "\0" in query:
        return refused("INVALID_REQUEST", "query must be one line of text")
    if not all(isinstance(value, bool) for value in options.values()):
        return refused("INVALID_REQUEST", "regex, match_case and include_ignored must be booleans")
    remote = _remote.target(project_id)
    if remote is not None:
        root = remote.full(path or "")
    else:
        found, problem = _resolve(project_id, path or "")
        if problem:
            return refused(problem.code, problem)
        if not os.path.isdir(found):
            return refused("NOT_FOUND", "project path not found or is not a directory")
        root = found
    try:
        with cancel_scope(_Superseded(superseded)):
            lines, more, incomplete = matching_lines(
                root, query, fs=remote.fs if remote is not None else None, fixed_strings=not options["regex"],
                case_insensitive=not options["match_case"], include_ignored=options["include_ignored"],
                limit=_MAX_LINES)
    except Cancelled:
        if not superseded():
            raise
        return refused("SUPERSEDED", "a newer query replaced this one")
    except SearchFailed as failure:
        if isinstance(failure.__cause__, ConnectionError):
            return refused("UNREACHABLE", str(failure))
        # The last line of what ripgrep says names the mistake; those before show where it is.
        said = str(failure).strip().splitlines()[-1].strip().removeprefix("error: ")
        return refused("INVALID_PATTERN" if options["regex"] else "IO_ERROR", said)
    files: dict[str, list[dict]] = {}
    for line in lines:
        name = f"{path}/{line.path}" if path else line.path
        files.setdefault(name, []).append({"line": line.number, "text": line.text})
    return {
        "project_id": project_id, "path": path or "", "error_code": None, "status": "ready",
        "files": [{"path": name, "lines": files[name]} for name in sorted(files, key=lambda name: (name.casefold(), name))],
        "count": len(lines), "more": more, "incomplete": list(incomplete),
    }
