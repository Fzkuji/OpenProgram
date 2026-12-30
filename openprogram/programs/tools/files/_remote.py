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

from collections import deque
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
import os
import posixpath
import re
import shlex
import tempfile
from typing import Any, Callable, Optional

from openprogram.host._platform.filesystem import filesystem_path
from openprogram.host.backend.mesh import (
    MeshExecutionBackend,
    MeshTarget,
    format_mesh_uri,
    parse_mesh_uri,
    text_there,
)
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
from openprogram.state.files.search_scope import SKIPPED_FOLDERS, VERSION_CONTROL, matcher, normalized_glob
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
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(data)
        try:
            out = local._read_pdf(tmp.name, offset, limit)
        finally:
            os.unlink(tmp.name)
        return out.replace(tmp.name, f"{host}:{path}")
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

    def _machine(self, _path: str) -> Any:
        """Under what the read baseline of the file is kept."""
        return self.fs.machine

    def _uri(self, path: str) -> str:
        """How the undo of a turn names the file."""
        return file_uri(self.fs.machine, path)

    def _read(self, path: str) -> bytes:
        return self.fs.read_bytes(path)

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
        data = self._ask(self._read, path)
        if data is not None and (state := check_fresh(self._machine(path), path, data)) != FRESH:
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
        mark_seen(self._machine(path), path, data)

    def announce(self, path: str, op: str, _text: str | None) -> None:
        _emit(path, op)


def _octal(mode: int | None) -> str:
    return "" if mode is None else f"{mode:03o}"


def place(*paths: str) -> ThisComputer | OnMachine:
    """Where the files at ``paths`` are, for a tool that changes them: where the conversation works, or on paired
    computers."""
    fs = remote_target()
    if fs is not None:
        return OnMachine(fs)
    return OnPairedComputer() if any(map(is_mesh_uri, paths)) else THIS_COMPUTER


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


# ---- native mesh:// URI dispatch across paired computers -----------------


_MESH_BACKEND_FACTORY: ContextVar[Optional[Callable[[MeshTarget], MeshExecutionBackend]]] = ContextVar(
    "openprogram_mesh_backend_factory",
    default=None,
)
_MESH_URI_AUTH_CONTEXT: ContextVar[Optional[dict[str, object]]] = ContextVar(
    "openprogram_mesh_uri_auth_context",
    default=None,
)


def set_mesh_backend_factory(
    factory: Optional[Callable[[MeshTarget], MeshExecutionBackend]],
) -> None:
    """Bind or clear an override factory constructing ``MeshExecutionBackend`` for ``mesh://`` URIs."""
    _MESH_BACKEND_FACTORY.set(factory)


def set_mesh_uri_auth_context(ctx: Optional[dict[str, object]]) -> None:
    """Bind or clear caller authority/taint context for ``mesh://`` URI checks."""
    _MESH_URI_AUTH_CONTEXT.set(ctx)


def _assert_mesh_uri_authorized(uri: str, *, write: bool = False) -> None:
    """Require host-owner authority and non-tainted session context for native ``mesh://`` operations.

    A refusal is raised as :class:`~openprogram.runtime.permissions.refusal.Refused`, which the
    tool executor turns into the standard denied result; the ``mesh_*`` helpers let it through.
    """
    from openprogram.runtime.permissions import refusal

    if os.environ.get("OPENPROGRAM_ALLOW_SCOPED_MESH_URI", "").strip().lower() in {"1", "true", "yes", "on"}:
        return
    auth_ctx = _MESH_URI_AUTH_CONTEXT.get()
    if auth_ctx is None and _MESH_BACKEND_FACTORY.get() is not None:
        return
    if isinstance(auth_ctx, dict):
        tier = str(auth_ctx.get("authority_tier") or "owner").strip().lower()
        sp_kind = str(auth_ctx.get("speaker_kind") or "").strip().lower()
        taint = str(auth_ctx.get("taint_tier") or "trusted_owner").strip().lower()
        from openprogram.state.authority import SCOPED_SPEAKER_KINDS

        if tier != "owner" or sp_kind in SCOPED_SPEAKER_KINDS:
            raise refusal.mesh_owner(uri, "work with scoped or non-owner authority")
        if taint == "suspicious_injection" or (write and taint == "untrusted_external"):
            raise refusal.mesh_taint(uri, taint)
        return

    try:
        from openprogram.runtime.permissions import session_facts
        from openprogram.state.safeguards import taint_ledger as _taint
        from openprogram.state.authority import LOCAL_OWNER_SPEAKER, SCOPED_SPEAKER_KINDS
        from openprogram.state.paths import get_run_state_path, get_state_dir

        sf = session_facts.facts()
        exec_id = sf.current_execution_id()
        sid = sf.current_session_id()
        if exec_id:
            from openprogram.runtime.execution.store import ExecutionStore

            estore = ExecutionStore(get_run_state_path())
            exec_rec = estore.get_execution(exec_id)
            if exec_rec is not None:
                req = sf.turn_request_for(estore, exec_rec)
                if req is not None:
                    req_tier = str(getattr(req, "authority_tier", "") or "").strip().lower()
                    req_kind = str(getattr(req, "speaker_kind", "") or "").strip().lower()
                    req_spid = str(getattr(req, "speaker_id", "") or "").strip()
                    if (req_tier and req_tier != "owner") or req_kind in SCOPED_SPEAKER_KINDS or (
                        req_spid and req_spid != LOCAL_OWNER_SPEAKER
                    ):
                        raise refusal.mesh_owner(uri, "a turn the owner did not start")
        if sid and (
            _taint._DEFAULT_LEDGER is not None
            or (get_state_dir() / "security" / "taint_ledger.sqlite").exists()
        ):
            rec = _taint.get_taint_ledger().get_session(sid)
            if rec is not None and (
                rec.tier == "suspicious_injection" or (write and rec.tier == "untrusted_external")
            ):
                raise refusal.mesh_taint(uri, rec.tier)
    except refusal.Refused:
        raise
    except Exception as exc:
        raise refusal.mesh_check_failed(uri, f"{type(exc).__name__}: {exc}") from exc


def is_mesh_uri(path: str | None) -> bool:
    """Return True when *path* targets a paired mesh computer via ``mesh://<node>/<project>[/<path>]``."""
    return isinstance(path, str) and path.strip().startswith("mesh://")


@dataclass(frozen=True)
class _MeshMachineRef:
    id: str


def _mesh_backend(uri: str, *, write: bool = False) -> tuple[MeshExecutionBackend, MeshTarget, str]:
    _assert_mesh_uri_authorized(uri, write=write)
    target = parse_mesh_uri(uri)
    factory = _MESH_BACKEND_FACTORY.get()
    backend = factory(target) if factory is not None else MeshExecutionBackend(target.node_id, target.project_id)
    canon = format_mesh_uri(target.node_id, target.project_id, target.rel_path)
    return backend, target, canon


def mesh_read(uri: str, offset: int, limit: int, *, outline: bool = False) -> str:
    """Read a file on a paired mesh computer via ``mesh://<node>/<project>/<path>``."""
    from . import read as local
    from ._edit_match import line_texts

    try:
        backend, target, canon = _mesh_backend(uri)
        if not target.rel_path:
            return f"Error: {canon} is a project root, not a file"
        text, missing = text_there(backend.read_file_result(target.rel_path))
    except (ValueError, PermissionError, FileNotFoundError, ConnectionError, RuntimeError) as exc:
        return f"Error reading {uri}: {exc}"

    warning = f"[This file cannot be changed from here: {missing}]" if missing else None
    if outline:
        return local.format_outline(target.rel_path, text.removeprefix("\ufeff"), offset, limit, shown=canon, warning=warning)
    data = text.encode("utf-8", "replace")
    mark_seen(_MeshMachineRef(backend.machine_id), canon, data)
    return local.numbered_page(line_texts(text.removeprefix("\ufeff")), offset, limit, shown=canon, path=target.rel_path,
                               warning=warning)


def _local_mesh_actor_id(backend: MeshExecutionBackend) -> str:
    with contextlib.suppress(Exception):
        if hasattr(backend, "_get_store"):
            st = backend._get_store()
            if st is not None:
                return str(st.get_identity().node_id)
    return str(getattr(backend, "machine_id", "local") or "local")


def _lease_project_id(target: MeshTarget) -> str:
    """The project's own id, which write leases are keyed by: ``mesh://B/B:app`` and
    ``mesh://B/app`` name the same project, and both lease ``app``."""
    node_part, sep, project = target.project_id.partition(":")
    return project if sep and project and node_part == target.node_id else target.project_id


class OnPairedComputer(OnMachine):
    """The files of paired computers, by their ``mesh://`` URI. What is read and written here is their text
    in UTF-8: the computer that has a file decodes and encodes it, and compares it with that text."""

    def __init__(self) -> None:
        self._files: dict[str, tuple[MeshExecutionBackend, MeshTarget]] = {}
        self._leases: dict[str, tuple[str, int]] = {}

    def _asked(self, operation: str, path: str, *args: Any, **options: Any) -> dict[str, Any]:
        backend, target = self._files[path]
        try:
            return getattr(backend, operation)(target.rel_path, *args, **options)
        except RuntimeError as exc:
            raise OSError(str(exc)) from exc

    def _machine(self, path: str) -> _MeshMachineRef:
        return _MeshMachineRef(self._files[path][0].machine_id)

    def _uri(self, path: str) -> str:
        return path

    def _read(self, path: str) -> bytes:
        text, missing = text_there(self._asked("read_file_result", path))
        if missing:
            raise Refused(f"Error: refusing to change {path}: {missing}")
        return text.encode("utf-8")

    def locate(self, path: str, tool: str, *, creates: bool = False) -> tuple[str, str | None]:
        if not is_mesh_uri(path):
            raise Refused(f"Error: {tool} cannot mix local paths and mesh:// URIs in one patch")
        try:
            backend, target, canon = _mesh_backend(path, write=True)
        except (OSError, ValueError) as exc:
            raise Refused(f"Error: {exc}") from exc
        if not target.rel_path:
            raise Refused(f"Error: {canon} is a project root, not a file")
        self._files[canon] = backend, target
        return canon, None

    def shown(self, path: str) -> str:
        return path

    def taken(self, path: str) -> bool:
        said = self._ask(lambda uri: self._asked("stat_file", uri), path)
        return said is not None and bool(said.get("exists", True))

    def mode(self, _path: str) -> int | None:
        return None

    def staged(self, _source_path: str, _path: str) -> bytes:
        raise Refused("Error: source_path is not available for mesh:// URIs; pass text content directly")

    def prepare(self, change: Change) -> None:
        from openprogram.operations.mesh.continuity import get_mesh_continuity_hub
        # The limit of the computer that receives the write, checked here before any file changes.
        from openprogram.operations.mesh.remote_ops import _MAX_WRITE_BYTES

        if len(change.after or b"") > _MAX_WRITE_BYTES:
            raise Refused(f"Error: {change.path} exceeds max write size {_MAX_WRITE_BYTES} bytes")
        backend, target = self._files[change.path]
        holder = _local_mesh_actor_id(backend)
        granted, lease = get_mesh_continuity_hub().acquire_resource_lease(
            _lease_project_id(target), target.rel_path, holder, ttl_s=30.0, reason=f"mesh_tool:{change.path}"[:128])
        if not granted:
            raise Refused(f"Error: {change.path} is write-locked by {lease.holder_node_id} "
                          f"(scope={lease.scope}, fencing_token={lease.fencing_token})")
        self._leases[change.path] = holder, int(lease.fencing_token)
        super().prepare(change)

    def _release(self, path: str) -> None:
        from openprogram.operations.mesh.continuity import get_mesh_continuity_hub

        if path not in self._leases:
            return
        target = self._files[path][1]
        holder, token = self._leases.pop(path)
        with contextlib.suppress(Exception):
            get_mesh_continuity_hub().release_resource_lease(
                _lease_project_id(target), target.rel_path, holder, fencing_token=token)

    def take_back(self, change: Change, _attempt: None, _error: str) -> None:
        self._release(change.path)

    def write(self, change: Change) -> None:
        condition = {"expected": version(change.before), "fencing_token": self._leases[change.path][1]}
        if change.after is None:
            self._asked("delete_file", change.path, **condition)
        else:
            self._asked("write_file", change.path, change.after.decode("utf-8"), **condition)

    def record(self, change: Change) -> None:
        super().record(change)
        self._release(change.path)


def mesh_list_dir(uri: str, show_hidden: bool = False) -> str:
    """List directory contents on a paired mesh computer via ``mesh://`` URI."""
    from .list import _fmt_size

    try:
        backend, target, _canon = _mesh_backend(uri)
        entries = backend.list_files(target.rel_path)
    except (ValueError, PermissionError, FileNotFoundError, ConnectionError, RuntimeError) as exc:
        return f"Error listing {uri}: {exc}"

    rows: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        if not name or (not show_hidden and name.startswith(".")):
            continue
        if entry.get("is_dir"):
            rows.append(f"{name}/")
        else:
            size = int(entry.get("size") or 0)
            rows.append(f"{name}  {_fmt_size(size)}")
    rows.sort(key=lambda r: r.rstrip("/").split("  ")[0])
    if not rows:
        return f"(empty{' — pass show_hidden=true to include dotfiles' if not show_hidden else ''})"
    return "\n".join(rows)


def _below(folder: str, path: str) -> str:
    """``path`` from ``folder`` on, both from the project folder."""
    return path.removeprefix(f"{folder}/") if folder else path


def mesh_grep(
    pattern: str,
    uri: str,
    glob_filter: str | None = None,
    output_mode: str = "files_with_matches",
    case_insensitive: bool = False,
    *,
    file_type: str | None = None,
    fixed_strings: bool = False,
    context_lines: int = 0,
    head_limit: int | None = None,
    offset: int = 0,
    include_ignored: bool = False,
) -> str:
    """Search files inside a paired mesh project via ``mesh://`` URI."""
    from .grep import _matches_file_type, with_ignored_hint

    matches_glob = matcher(glob_filter or "")
    if matches_glob is None:
        return f"Error: invalid glob pattern {glob_filter!r}: a `[` or `{{` is not closed"
    try:
        backend, target, canon = _mesh_backend(uri)
        eff_pat = str(pattern)
        answer = backend.grep_result(
            eff_pat,
            target.rel_path,
            fixed_strings=bool(fixed_strings),
            case_insensitive=bool(case_insensitive),
            glob_filter=str(glob_filter or ""),
            file_type=str(file_type or ""),
            context_lines=max(0, min(10, int(context_lines or 0))),
            include_ignored=bool(include_ignored),
            max_matches=500 if output_mode != "content" or head_limit is None else min(500, max(1, int(offset or 0) + int(head_limit))),
        )
    except (ValueError, PermissionError, FileNotFoundError, ConnectionError, RuntimeError) as exc:
        return f"Error grepping {uri}: {exc}"

    matches = answer.get("matches") or []
    note = str(answer.get("incomplete") or "")
    if len(matches) >= 500:
        note = "Only the first 500 matching lines were read; narrow the pattern, the path or the glob."
    note = f"\n[{note}]" if note else ""
    filtered: list[tuple[str, int, str, str]] = []
    for m in matches:
        if not isinstance(m, dict):
            continue
        rel = str(m.get("path") or "").lstrip("/")
        if not matches_glob(_below(target.rel_path, rel)):
            continue
        if file_type and not _matches_file_type(posixpath.basename(rel), file_type):
            continue
        try:
            m_uri = format_mesh_uri(target.node_id, target.project_id, rel)
        except ValueError:
            continue
        mkind = str(m.get("kind") or "match")
        filtered.append((m_uri, int(m.get("line") or 0), str(m.get("text") or ""), mkind))

    if not filtered:
        return ("No matches" if include_ignored else with_ignored_hint("No matches")) + note
    start = max(0, int(offset))
    cap = 500 if head_limit is None else max(1, int(head_limit))
    if output_mode == "content":
        rows = [
            f"{m_uri}-{ln}-{txt}" if mkind == "context" else f"{m_uri}:{ln}:{txt}"
            for m_uri, ln, txt, mkind in filtered
        ]
        paged = rows[start : start + cap]
        return ("\n".join(paged) if paged else "No matches") + note
    if output_mode == "count":
        counts: dict[str, int] = {}
        for m_uri, _ln, _txt, mkind in filtered:
            if mkind == "context":
                continue
            counts[m_uri] = counts.get(m_uri, 0) + 1
        rows = [f"{m_uri}:{cnt}" for m_uri, cnt in counts.items()]
        paged = rows[start : start + cap]
        return ("\n".join(paged) if paged else "No matches") + note
    seen_files = list(dict.fromkeys(m_uri for m_uri, _ln, _txt, mkind in filtered if mkind != "context"))
    if not seen_files:
        seen_files = list(dict.fromkeys(m_uri for m_uri, _ln, _txt, _mk in filtered))
    paged = seen_files[start : start + cap]
    return ("\n".join(paged) if paged else "No matches") + note


def mesh_glob(pattern: str, uri: str, *, include_ignored: bool = False) -> str:
    """Match files under a paired mesh directory via ``mesh://`` URI."""
    raw_pat = str(pattern or "").strip()
    if raw_pat.startswith("/") or ".." in raw_pat.replace("\\", "/").split("/"):
        return (
            f"Error: pattern must be relative to `path` and must not escape it, got {pattern!r}"
        )
    try:
        backend, target, canon = _mesh_backend(uri)
    except (ValueError, PermissionError, FileNotFoundError, ConnectionError, RuntimeError) as exc:
        return f"Error globbing {uri}: {exc}"

    matches = matcher(raw_pat)
    if matches is None:
        return f"Error: invalid glob pattern {pattern!r}: a `[` or `{{` is not closed"
    base_rel = target.rel_path
    skipped = (VERSION_CONTROL if include_ignored else SKIPPED_FOLDERS) - set(normalized_glob(raw_pat).split("/"))
    q: deque[tuple[str, int]] = deque([(base_rel, 0)])
    matched_uris: list[str] = []
    dirs_visited = 0

    try:
        listed = backend.find_files(base_rel, raw_pat, include_ignored=include_ignored)
        # A computer with an older version lists one folder at a time and reads no ignore file.
        while listed is None and q and dirs_visited < 500:
            cur_dir, depth = q.popleft()
            dirs_visited += 1
            entries = backend.list_files(cur_dir)
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or "")
                if not name or name in {".", ".."} or name in skipped or "/" in name or "\\" in name:
                    continue
                child_rel = f"{cur_dir}/{name}" if cur_dir else name
                if entry.get("is_dir"):
                    if depth < 8:
                        q.append((child_rel, depth + 1))
                    continue
                if matches(_below(base_rel, child_rel)):
                    try:
                        matched_uris.append(format_mesh_uri(target.node_id, target.project_id, child_rel))
                    except ValueError:
                        continue
        for child_rel in listed or ():
            with contextlib.suppress(ValueError):
                matched_uris.append(format_mesh_uri(target.node_id, target.project_id, child_rel))
    except (ValueError, PermissionError, FileNotFoundError, ConnectionError, RuntimeError) as exc:
        return f"Error globbing {uri}: {exc}"

    stopped = ""
    if listed is None:
        matched_uris = sorted(set(matched_uris))
        if q:
            stopped = (f"\n[Stopped after {dirs_visited} folders. Name a smaller folder in the URI, or update "
                       "OpenProgram on that computer: newer versions list all of it.]")
    if not matched_uris:
        hint = "" if include_ignored else " (ignored files are left out; `include_ignored=true` lists them)"
        return f"No matches for {pattern!r} under {canon}{hint}{stopped}"
    if len(matched_uris) > 500:
        return f"# {len(matched_uris)} matches (showing 500)\n" + "\n".join(matched_uris[:500]) + stopped
    return f"# {len(matched_uris)} matches\n" + "\n".join(matched_uris) + stopped


__all__ = [
    "glob",
    "grep",
    "is_mesh_uri",
    "list_dir",
    "mesh_glob",
    "mesh_grep",
    "mesh_list_dir",
    "mesh_read",
    "read",
    "remote_target",
    "resolve_remote",
    "set_mesh_backend_factory",
    "set_mesh_uri_auth_context",
]
