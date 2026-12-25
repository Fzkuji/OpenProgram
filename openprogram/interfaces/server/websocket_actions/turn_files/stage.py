"""Stage and unstage from the Review pane's Unstaged and Staged scopes.

A hunk goes through ``git apply --cached`` (``--reverse`` to unstage):
Git checks the hunk's context against the index, so a hunk the index no
longer matches is a conflict and nothing changes. The client's hunk says
which lines; their bytes come from the scope snapshot, because the text
the pane shows can have lost bytes of a file whose encoding is not known. A whole file goes
through ``git add`` or ``git reset``.
The caller has already checked that the file is in the scope snapshot the
client is showing.
"""
from __future__ import annotations

from pathlib import Path

from .diff_shared import _file_lines
from .diff_shared import _shown_lines

_MAX_HUNK_LINES = 5000
# A clean filter (LFS, a notebook stripper) reads the whole file on ``git add``.
_STAGE_SECONDS = 120.0
_PREFIXES = (" ", "+", "-")


def _valid_hunk(hunk: dict) -> bool:
    """``hunk`` carries ``old_start`` / ``new_start`` (1-based, as in the
    ``@@`` header) and ``lines``: the hunk body, each line with its
    `` ``/``+``/``-`` prefix."""
    lines = hunk.get("lines")
    return (
        all(isinstance(hunk.get(key), int) and not isinstance(hunk.get(key), bool) and hunk[key] >= 0
            for key in ("old_start", "new_start"))
        and isinstance(lines, list)
        and 0 < len(lines) <= _MAX_HUNK_LINES
        and all(isinstance(line, str) and line[:1] in _PREFIXES for line in lines)
        and any(line[0] != " " for line in lines)
    )


def _side(content: bytes, start: int, shown: list[str]) -> list[bytes] | None:
    """The bytes of one side's lines, or None when the pane did not show
    these lines at ``start``."""
    # A side without lines is named by the line before it (unified diff rule).
    first = start - 1 if shown else start
    lines = slice(max(first, 0), first + len(shown))
    if [line.removesuffix("\n") for line in _shown_lines(content)[lines]] != shown:
        return None
    return _file_lines(content)[lines]


def _quoted(name: str) -> str:
    """``name`` in Git's C-style quotes: no character in it can end or change the name."""
    return '"' + "".join(
        chr(byte) if 0x20 <= byte < 0x7F and byte not in b'"\\' else f"\\{byte:03o}"
        for byte in name.encode("utf-8")
    ) + '"'


def hunk_patch(name: str, hunk: dict, before: bytes, after: bytes) -> bytes | None:
    """A one-hunk patch for ``name``, or None when the hunk is not part of
    the change from ``before`` to ``after``."""
    lines = hunk["lines"]
    old = _side(before, hunk["old_start"], [line[1:] for line in lines if line[0] != "+"])
    new = _side(after, hunk["new_start"], [line[1:] for line in lines if line[0] != "-"])
    if old is None or new is None:
        return None
    body = []
    old_lines, new_lines = iter(old), iter(new)
    for line in lines:
        raw = next(new_lines if line[0] == "+" else old_lines)
        if line[0] == " " and next(new_lines) != raw:
            return None
        body += [line[0].encode(), raw]
        if not raw.endswith(b"\n"):
            body.append(b"\n\\ No newline at end of file\n")
    old_name, new_name = _quoted(f"a/{name}"), _quoted(f"b/{name}")
    header = (
        f"diff --git {old_name} {new_name}\n--- {old_name}\n+++ {new_name}\n"
        f"@@ -{hunk['old_start']},{len(old)} +{hunk['new_start']},{len(new)} @@\n"
    )
    return header.encode("utf-8") + b"".join(body)


def _converted_on_add(root: Path, rel: str) -> bool:
    """``git add`` stores something other than the file's own lines: a clean
    filter (LFS, a notebook stripper) or another encoding. ``git apply``
    runs neither, so a hunk would go in as it is."""
    from .diff import _git_output

    fields = _git_output(root, "check-attr", "-z", "filter", "working-tree-encoding", "--", rel).split(b"\0")
    return any(value not in {b"unspecified", b"unset", b"set"} for value in fields[2::3])


def stage_change(
    root: Path, segment: str, member: dict, hunk: dict | None,
    sides: tuple[bytes | None, bytes | None],
) -> dict:
    """Stage (``segment`` "unstaged") or unstage (``segment`` "staged")
    one hunk, or the whole file when ``hunk`` is None.

    ``root`` is the project's folder, at the top of its checkout or inside
    it. ``sides`` is the file before and after the change as the snapshot
    holds it, for a hunk to take its lines from.
    """
    from .diff import _checkout_prefix, _git_output

    rel = str(member.get("rel") or "")
    if not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
        return {"status": "error", "error_code": "INVALID_REQUEST", "error": "unsafe path"}
    if hunk is not None:
        before, after = sides
        if (member.get("op") in {"add", "delete"} or member.get("binary") or before is None or after is None
                or (segment == "unstaged" and _converted_on_add(root, rel))):
            return {"status": "error", "error_code": "INVALID_REQUEST",
                    "error": "stage the whole file instead"}
        if not _valid_hunk(hunk):
            return {"status": "error", "error_code": "INVALID_REQUEST", "error": "invalid hunk"}
        # A patch names its file from the top of the checkout. Given any other
        # name, Git skips it and still reports success.
        patch = hunk_patch(_checkout_prefix(root) + rel, hunk, before, after)
        if patch is None:
            return {"status": "conflict", "error_code": "CONFLICT",
                    "error": "the file no longer matches this change"}
        args = ["apply", "--cached", "--whitespace=nowarn"]
        if segment == "staged":
            args.append("--reverse")
        try:
            _git_output(root, *args, "-", input_data=patch, timeout=_STAGE_SECONDS)
        except OSError as exc:
            return {"status": "conflict", "error_code": "CONFLICT", "error": str(exc)}
        return {"status": "ready"}
    paths = [rel]
    # A rename moves with its old path. A copy's source is a file of its own.
    old_rel = member.get("old_rel") if member.get("op") == "rename" else None
    if isinstance(old_rel, str) and old_rel and not Path(old_rel).is_absolute() \
            and ".." not in Path(old_rel).parts:
        paths.append(old_rel)
    # Unlike restore --staged, reset also works before the first commit.
    command = ("add", "--all") if segment == "unstaged" else ("reset", "-q")
    try:
        # As a pattern, "[id].tsx" would take i.tsx and d.tsx too.
        _git_output(root, "--literal-pathspecs", *command, "--", *paths, timeout=_STAGE_SECONDS)
    except OSError as exc:
        return {"status": "error", "error_code": "UNAVAILABLE", "error": str(exc)}
    return {"status": "ready"}
