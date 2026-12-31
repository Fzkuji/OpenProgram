"""File tools for a conversation whose files are on another machine.

Each file tool checks :func:`remote_target` first; when the running
conversation's environment keeps its files on its own machine (its shell
kind declares ``remote_files``) the tool delegates to the matching
function here, which works on that machine's disk through
:class:`openprogram.host.machines.remote.RemoteFS`. Output formats match
the local tools so the model sees the same shapes either way. The tools that
change files run the same lines everywhere, with :func:`place` for what
depends on the machine.

A write, an edit and a patch are recorded for the undo of the turn under
the file's machine and path (``machine://<id>/…``), as those on this
computer are. What a shell command changes there is not.
"""
from __future__ import annotations

import contextlib
import os
import posixpath
import re
import shlex
from typing import Any, Callable, Optional

from openprogram.host._platform.filesystem import filesystem_path
from openprogram.host.machines.remote import (
    FRESH,
    RemoteFS,
    check_fresh,
    file_uri,
    mark_seen,
    own_path,
    remote_fs,
    stale_message,
    version,
)
from openprogram.state.files.search_scope import matcher, normalized_glob
from openprogram.state.files.text_encoding import HEAD_BYTES, holds_text, wide_encoding
from openprogram.state.store.snapshot.checkpoint.helpers import (
    checkpoint_after_mesh_edit,
    checkpoint_before_mesh_edit,
)

from .changing import THIS_COMPUTER, Change, Refused, ThisComputer


def remote_target() -> Optional[RemoteFS]:
    return remote_fs()


def resolve_remote(path: str | None, fs: Optional[RemoteFS] = None) -> tuple[Optional[str], Optional[str]]:
    """``(absolute_path, error)``. Relative paths join the remote folder
    the conversation runs in; nothing touches the host filesystem. With a WSL
    distribution as ``fs`` a path may also be spelled the Windows way, as a
    file dropped on the App is named."""
    if not path:
        from openprogram.state.worktree.context import current_worktree_path
        base = current_worktree_path()
        if not base:
            return None, "Error: no remote folder is bound; pass an absolute path"
        return base, None
    if "\x00" in path:
        return None, "Error: path contains a NUL character"
    if fs is not None and fs.machine is not None:
        path = own_path(fs.machine, path)
    if path.startswith("/"):
        return posixpath.normpath(path), None
    from openprogram.state.worktree.context import current_worktree_path
    base = current_worktree_path()
    if not base or not base.startswith("/"):
        return None, f"Error: path must be absolute, got {path!r}"
    return posixpath.normpath(posixpath.join(base, path)), None


def _emit(path: str, op: str) -> None:
    # emit_safe swallows its own failures.
    from openprogram.runtime.events import emit_safe
    emit_safe("file.changed", "tool", {"path": path, "op": op, "remote": True})


# ---- read ---------------------------------------------------------------


def read(fs: RemoteFS, file_path: str, offset: int, limit: int, region: list[int] | None = None,
         cells: str | None = None, *, outline: bool = False) -> Any:
    from . import _office, read as local
    from ._edit_match import line_texts
    from openprogram.models.providers.shared.image_scaling import mime_of

    path, err = resolve_remote(file_path, fs)
    if err:
        return err
    assert path is not None
    try:
        data = fs.read_bytes(path)
    except FileNotFoundError:
        return f"Error: file not found: {path}"
    except IsADirectoryError:
        return f"Error: {path} is a directory, not a file"
    except (OSError, ConnectionError) as exc:
        return f"Error reading {path}: {exc}"
    host = fs.label
    if not outline:
        mark_seen(fs.machine, path, data)
    if path.lower().endswith(".pdf") or data[:5] == b"%PDF-":
        if outline:
            return local._outline_unavailable(f"{host}:{path}", "PDF document")
        return local._read_pdf(f"{host}:{path}", offset, limit, data)
    if mime_of(data[:32]):
        if outline:
            return local._outline_unavailable(f"{host}:{path}", "binary file")
        return local._read_image(path, len(data), lambda: data, region, shown=f"{host}:{path}")
    if region is not None:
        return local._NO_REGION.format(f"{host}:{path}")
    if _office.is_office(path, data):
        if outline:
            return local._outline_unavailable(f"{host}:{path}", "office document")
        return _office.read_office(data, len(data), offset, limit, cells, shown=f"{host}:{path}", path=path)
    if cells:
        return _office.NO_CELLS.format(f"{host}:{path}")
    if posixpath.splitext(path)[1].lower() in local._BINARY_EXTENSIONS or not holds_text(data):
        if outline:
            return local._outline_unavailable(f"{host}:{path}", "binary file")
        import mimetypes
        media = mimetypes.guess_type(path)[0] or "application/octet-stream"
        return f"# {host}:{path} (binary, {len(data)} bytes, {media})"
    text, note = _shown_text(data)
    if outline:
        return local.format_outline(path, text, offset, limit, shown=f"{host}:{path}", warning=note)
    return local.numbered_page(line_texts(text), offset, limit, shown=f"{host}:{path}", path=path, warning=note)


def _shown_text(data: bytes) -> tuple[str, str | None]:
    """The text to show of a file's bytes, and what the model is told about its encoding, as for a local file."""
    from . import read as local

    wide = wide_encoding(data[:HEAD_BYTES])
    if wide is not None:
        return data[len(wide[1]):].decode(wide[0], "replace"), None
    try:
        return data.decode("utf-8-sig"), None
    except UnicodeDecodeError:
        return local.legacy_text(data) or (data.decode("utf-8-sig", "replace"), local._NOT_UTF8)


# ---- write / edit / apply_patch -------------------------------------------


def kept_here(path: str | None) -> str | None:
    """The place on this computer of what ``path`` names when it was attached to this conversation, which works on
    another machine: a file the conversation keeps, or a file or folder attached by its place here."""
    from openprogram.runtime.execution.run_control import get_current_session_id
    from openprogram.state.attachments import attached_here, kept_file

    if not path or "\x00" in path:
        return None
    session = get_current_session_id()
    found = kept_file(path, session) or attached_here(path, session)
    return str(found) if found is not None else None


class OnMachine:
    """The files of a project's machine, for the tools that change files; the operations of ``changing.ThisComputer``."""

    def __init__(self, fs: RemoteFS) -> None:
        self.fs = fs

    def _uri(self, path: str) -> str:
        """How the undo of a turn names the file."""
        return file_uri(self.fs.machine, path)

    def _ask(self, call: Callable[[str], Any], path: str) -> Any:
        """What ``call`` finds out about ``path``, ``None`` without a file there."""
        try:
            return call(path)
        except FileNotFoundError:
            return None
        except IsADirectoryError as exc:
            raise Refused(f"Error: {self.shown(path)} is a directory, not a file") from exc
        except OSError as exc:
            raise Refused(f"Error reading {self.shown(path)}: {exc}") from exc

    def locate(self, path: str, _tool: str, *, creates: bool = False) -> tuple[str, str | None]:
        found, error = resolve_remote(path, self.fs)
        if found is None:
            raise Refused(error or "")
        return found, None

    def shown(self, path: str) -> str:
        return f"{self.fs.label}:{path}" if self.fs.machine is not None else path

    def file_named(self, path: str) -> str:
        return path

    def powershell_path(self, _path: str) -> str:
        return ""

    def taken(self, path: str) -> bool:
        return self._ask(self.fs.stat, path).exists

    def mode(self, path: str) -> int | None:
        said = self.fs.mode(path)
        return int(said, 8) if said else None

    def read_seen(self, path: str) -> bytes | None:
        data = self._ask(self.fs.read_bytes, path)
        if data is not None and (state := check_fresh(self.fs.machine, path, data)) != FRESH:
            raise Refused(stale_message(self.shown(path), state))
        return data

    def staged(self, source_path: str, path: str) -> bytes:
        """The bytes of ``source_path`` of the ``write`` tool: a file attached to the conversation, or one on that machine."""
        try:
            kept = kept_here(source_path)
            if kept is not None:
                with open(filesystem_path(kept), "rb") as stream:
                    return stream.read()
            source, _outside = self.locate(source_path, "write")
            if source == path:
                raise ValueError("source_path and file_path are the same file")
            return self.fs.read_bytes(source)
        except (OSError, ValueError) as exc:
            raise Refused(f"Error reading staged file: {type(exc).__name__}: {exc}") from exc

    def prepare(self, change: Change) -> None:
        if change.after is None:
            # Brought back, a deleted file gets these access rights; one that stays keeps its own.
            change.had = self._ask(self.mode, change.path)
        checkpoint_before_mesh_edit(self._uri(change.path), change.before, _octal(change.had))

    def take_back(self, _change: Change, _attempt: None, _error: str) -> None:
        """Preparing left nothing in the journal."""

    def write(self, change: Change) -> None:
        if change.after is None:
            self.fs.delete(change.path, expected=version(change.before))
        else:
            self.fs.write_bytes(change.path, change.after, mode=_octal(change.mode), expected=version(change.before))

    def record(self, change: Change) -> None:
        checkpoint_after_mesh_edit(self._uri(change.path), before_bytes=change.before, after_bytes=change.after,
                                   mode=_octal(change.had))

    def mark_seen(self, path: str, data: bytes) -> None:
        mark_seen(self.fs.machine, path, data)

    def announce(self, path: str, op: str, _text: str | None) -> None:
        _emit(path, op)


def _octal(mode: int | None) -> str:
    return "" if mode is None else f"{mode:03o}"


def place() -> ThisComputer | OnMachine:
    """Where the conversation works, for a tool that changes files."""
    fs = remote_target()
    return THIS_COMPUTER if fs is None else OnMachine(fs)


# ---- discovery ----------------------------------------------------------


def glob(fs: RemoteFS, pattern: str, path: str | None, *, include_ignored: bool = False) -> str:
    from openprogram.host.machines import search

    root, err = resolve_remote(path, fs)
    if err:
        return err
    assert root is not None
    if pattern.startswith("/") or ".." in pattern.replace("\\", "/").split("/"):
        return (f"Error: pattern must be relative to `path` and must not "
                f"escape it, got {pattern!r}")
    matches = matcher(pattern)
    if matches is None:
        return f"Error: invalid glob pattern {pattern!r}: a `[` or `{{` is not closed"
    if ("**" in pattern or "/" not in pattern) and root in ("/", "/root", "/home"):
        return (f"Error: refusing recursive glob over {root!r}. Scope `path` "
                "to the specific project directory instead.")
    try:
        found = search.files(fs, root, include_ignored=include_ignored, pattern=pattern)
    except (OSError, ConnectionError) as exc:
        return f"Error: {exc}"
    paths = [posixpath.join(root, file.path)
             for file in sorted(found, key=lambda file: file.mtime, reverse=True) if matches(file.path)]
    if not paths:
        hint = "" if include_ignored else " (ignored files are left out; `include_ignored=true` lists them)"
        return f"No matches for {pattern!r} under {fs.label}:{root}{hint}"
    if len(paths) > 500:
        return f"# {len(paths)} matches (showing 500 newest)\n" + "\n".join(paths[:500])
    return f"# {len(paths)} matches\n" + "\n".join(paths)


def _name_globs(glob_filter: str | None, file_type: str | None) -> list[str]:
    """Globs for file names that cover at least what ``glob_filter`` and ``file_type`` ask for."""
    from openprogram.state.files.search_scope import file_type_endings

    if file_type:
        return [f"*{ending}" for ending in file_type_endings(file_type)]
    last = normalized_glob(glob_filter or "").rpartition("/")[2]
    # A comma or brace over a ``/`` leaves no glob for the name alone.
    unclosed = last.count("{") != last.count("}")
    return [] if (glob_filter or "").startswith("!") or unclosed or last in ("", "*", "**") else [last]


_MAX_LEGACY_FILES = 50


def _legacy_texts(fs: RemoteFS, root: str, names: list[str] | None, wanted, include_ignored: bool,
                  glob_filter: str) -> dict[str, str]:
    """The text of the files under ``root`` that are in another known encoding than UTF-8, by their path from there."""
    from openprogram.host.machines import search
    from .grep import legacy_text_of

    listed = search.not_utf_8(fs, root, names=names, include_ignored=include_ignored, glob=glob_filter)
    # ``root`` is a file: it is read whatever the glob says.
    paths = [""] if listed is None else [path for path in listed if wanted is None or wanted(path)]
    texts: dict[str, str] = {}
    for path in paths[:_MAX_LEGACY_FILES]:
        try:
            found = legacy_text_of(fs.read_bytes(posixpath.join(root, path) if path else root))
        except ConnectionError:
            raise
        except OSError:
            continue  # Too large, or gone since the listing.
        if found is not None:
            texts[path] = found.text
    return texts


def matching_rows(
    fs: RemoteFS, pattern: str, root: str, output_mode: str, options: list[str], *,
    names: list[str] | None = None, wanted=None, fixed_strings: bool = False, multiline: bool = False,
    include_ignored: bool = False, max_lines: int = 500, glob: str = "", path_end: str = "",
    before: int = 0, after: int = 0,
):
    """The result lines of a search on the machine, and of its files in other encodings than UTF-8.

    The program there reads every file as UTF-8, so text outside ASCII in
    another encoding is searched here, in at most ``_MAX_LEGACY_FILES`` files.
    """
    from openprogram.host.machines import search
    from .grep import rows_of_text

    texts: dict[str, str] = {}
    regex = None
    if not pattern.isascii():
        flags = (re.IGNORECASE if "-i" in options else 0) | (re.MULTILINE | re.DOTALL if multiline else 0)
        with contextlib.suppress(re.error):  # The program there reads it, or says what is wrong.
            regex = re.compile(re.escape(pattern) if fixed_strings else pattern, flags)
            texts = _legacy_texts(fs, root, names, wanted, include_ignored, glob)
    if "" not in texts:
        yield from search.grep(
            fs, pattern, root, output_mode, options, names=names, fixed_strings=fixed_strings, multiline=multiline,
            wanted=(lambda path: path not in texts and (wanted is None or wanted(path))) if texts else wanted,
            include_ignored=include_ignored, max_lines=max_lines, glob=glob, path_end=path_end)
    for path, text in sorted(texts.items()):
        name = posixpath.join(root, path) if path else root
        yield from rows_of_text(name + path_end, text, regex, output_mode, before=before, after=after, multiline=multiline)


def grep(
    fs: RemoteFS,
    pattern: str,
    path: str | None,
    glob_filter: str | None,
    output_mode: str,
    case_insensitive: bool,
    *,
    file_type: str | None = None,
    context_lines: int | None = None,
    before_context: int | None = None,
    after_context: int | None = None,
    multiline: bool = False,
    fixed_strings: bool = False,
    head_limit: int | None = None,
    offset: int = 0,
    include_ignored: bool = False,
) -> str:
    from .grep import _page, with_ignored_hint

    root, err = resolve_remote(path, fs)
    if err:
        return err
    assert root is not None
    matches = matcher(glob_filter or "")
    if matches is None:
        return f"Error: invalid glob pattern {glob_filter!r}: a `[` or `{{` is not closed"
    options = ["-i"] if case_insensitive else []
    around = [max(0, int(lines or 0)) for lines in (
        (context_lines, context_lines) if before_context is None and after_context is None
        else (before_context, after_context))]
    if output_mode == "content":
        both = context_lines if before_context is None and after_context is None else None
        for name, lines in (("-B", before_context), ("-A", after_context), ("-C", both)):
            if lines is not None:
                options += [name, str(max(0, int(lines)))]
    names = _name_globs(glob_filter, file_type)
    # The names alone say it all for a glob without ``/``.
    filtered = glob_filter and (file_type or not names or "/" in normalized_glob(glob_filter))
    cap = 500 if head_limit is None else max(1, int(head_limit))
    try:
        answer = _page(matching_rows(
            fs, pattern, root, output_mode, options, names=names, wanted=matches if filtered else None,
            fixed_strings=fixed_strings, multiline=multiline, include_ignored=include_ignored,
            max_lines=max(0, int(offset)) + cap + 1, glob=glob_filter or "",
            before=around[0], after=around[1]), offset=offset, head_limit=cap)
    except (OSError, ConnectionError) as exc:
        return f"Error: {exc}"
    return answer if include_ignored or offset > 0 else with_ignored_hint(answer)


def list_dir(fs: RemoteFS, path: str, show_hidden: bool) -> str:
    from .list import _fmt_size

    root, err = resolve_remote(path, fs)
    if err:
        return err
    assert root is not None
    q = shlex.quote(root)
    command = (
        f"[ -d {q} ] || {{ echo 'not a directory' >&2; exit 2; }}; "
        f"cd {q} && for f in .* *; do "
        f"case \"$f\" in .|..) continue;; esac; "
        f"[ -e \"$f\" ] || [ -L \"$f\" ] || continue; "
        f"if [ -d \"$f\" ]; then printf 'd\\t%s\\n' \"$f\"; "
        f"else printf 'f\\t%s\\t%s\\n' \"$f\" \"$(wc -c < \"$f\" 2>/dev/null || echo -1)\"; fi; done"
    )
    try:
        code, out, errtext = fs.shell(command)
    except ConnectionError as exc:
        return f"Error: {exc}"
    if code == 2:
        return f"Error: not a directory: {root}"
    rows: list[str] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        name = parts[1]
        if not show_hidden and name.startswith("."):
            continue
        if parts[0] == "d":
            rows.append(f"{name}/")
        else:
            size = parts[2].strip() if len(parts) > 2 else "-1"
            rows.append(f"{name}  {_fmt_size(int(size))}" if size.isdigit()
                        else f"{name}  [unreadable]")
    rows.sort(key=lambda r: r.rstrip("/").split("  ")[0])
    if not rows:
        return f"(empty{' — pass show_hidden=true to include dotfiles' if not show_hidden else ''})"
    return "\n".join(rows)


__all__ = [
    "glob",
    "grep",
    "list_dir",
    "read",
    "remote_target",
    "resolve_remote",
]
