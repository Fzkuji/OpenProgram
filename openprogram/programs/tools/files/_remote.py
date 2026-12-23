"""File tools for a conversation whose files are on another machine.

Each file tool checks :func:`remote_target` first; when the running
conversation's environment keeps its files on its own machine (its shell
kind declares ``remote_files``) the tool delegates to the matching
function here, which works on that machine's disk through
:class:`openprogram.host.machines.remote.RemoteFS`. Output formats match
the local tools so the model sees the same shapes either way.

Remote files are outside the host's turn checkpoints, so revert/undo of
a turn does not restore them; the remote read-before-edit gate still
applies.
"""
from __future__ import annotations

from collections import deque
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
import fnmatch
import inspect
import os
import posixpath
import re
import shlex
import tempfile
from typing import Any, Callable, Optional

from openprogram.host.backend.mesh import (
    MeshExecutionBackend,
    MeshTarget,
    format_mesh_uri,
    parse_mesh_uri,
)
from openprogram.host.machines.remote import (
    FRESH,
    RemoteFS,
    check_fresh,
    mark_seen,
    own_path,
    remote_fs,
    stale_message,
)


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
         cells: str | None = None) -> Any:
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
    mark_seen(fs.machine, path, data)
    host = fs.label
    if path.lower().endswith(".pdf") or data[:5] == b"%PDF-":
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(data)
        try:
            out = local._read_pdf(tmp.name, offset, limit)
        finally:
            os.unlink(tmp.name)
        return out.replace(tmp.name, f"{host}:{path}")
    if mime_of(data[:32]):
        return local._read_image(path, len(data), lambda: data, region, shown=f"{host}:{path}")
    if region is not None:
        return local._NO_REGION.format(f"{host}:{path}")
    if _office.is_office(path):
        return _office.read_office(data, len(data), offset, limit, cells, shown=f"{host}:{path}", path=path)
    if cells:
        return _office.NO_CELLS.format(f"{host}:{path}")
    if (posixpath.splitext(path)[1].lower() in local._BINARY_EXTENSIONS
            or b"\0" in data[:8192]):
        import mimetypes
        media = mimetypes.guess_type(path)[0] or "application/octet-stream"
        return f"# {host}:{path} (binary, {len(data)} bytes, {media})"
    lines = line_texts(data.decode("utf-8", "replace"))
    return local.numbered_page(lines, offset, limit, shown=f"{host}:{path}", path=path)


# ---- write / edit ---------------------------------------------------------


def _gate(fs: RemoteFS, path: str) -> tuple[Optional[bytes], Optional[str]]:
    """Current bytes of an existing file plus a refusal when the agent
    never read it or it changed since. ``(None, None)`` = new file."""
    info = fs.stat(path)
    if not info.exists:
        return None, None
    if info.is_dir:
        return None, f"Error: {path} is a directory, not a file"
    data = fs.read_bytes(path)
    state = check_fresh(fs.machine, path, data)
    if state != FRESH:
        return data, stale_message(f"{fs.label}:{path}", state)
    return data, None


def write(fs: RemoteFS, file_path: str, content: str) -> str:
    path, err = resolve_remote(file_path, fs)
    if err:
        return err
    assert path is not None
    payload = content.encode("utf-8")
    try:
        _current, refusal = _gate(fs, path)
        if refusal:
            return refusal
        fs.write_bytes(path, payload)
    except (OSError, ConnectionError) as exc:
        return f"Error writing {path}: {exc}"
    mark_seen(fs.machine, path, payload)
    _emit(path, "write")
    return f"Wrote {len(content)} bytes to {fs.label}:{path}"


def edit(fs: RemoteFS, file_path: str, old_string: str, new_string: str,
         replace_all: bool) -> str:
    path, err = resolve_remote(file_path, fs)
    if err:
        return err
    assert path is not None
    if old_string == new_string:
        return "Error: old_string and new_string are identical — nothing to change"
    try:
        current, refusal = _gate(fs, path)
        if current is None and refusal is None:
            return f"Error: file not found: {path}"
        if refusal:
            return refusal
        assert current is not None
        try:
            text = current.decode("utf-8")
        except UnicodeDecodeError as exc:
            return f"Error: {path} is not valid UTF-8 ({exc}) and cannot be edited as text"
        from ._edit_match import format_line_list, format_not_found_diagnostic, plan_edit
        match = plan_edit(text, old_string, new_string, replace_all)
        if match.status == "not_found":
            diag = format_not_found_diagnostic(text, old_string)
            base_err = f"Error: old_string not found in {path}"
            return f"{base_err}\n{diag}" if diag else base_err
        if match.status == "ambiguous":
            where = (f" after normalizing {' and '.join(match.normalizations)}"
                     if match.normalizations else "")
            at_lines = format_line_list(match.line_numbers, match.count)
            return (f"Error: old_string occurs {match.count} times in {path}{at_lines}{where}. "
                    "Add surrounding context to make it unique, or set replace_all=true.")
        new_text = match.new_text or ""
        payload = new_text.encode("utf-8")
        fs.write_bytes(path, payload)
    except (OSError, ConnectionError) as exc:
        return f"Error editing {path}: {exc}"
    mark_seen(fs.machine, path, payload)
    _emit(path, "edit")
    replaced = match.count
    return (f"Edited {fs.label}:{path} "
            f"({replaced} replacement{'s' if replaced != 1 else ''}{match.note()})")


def apply_patch(fs: RemoteFS, sections: list[tuple[str, str, list[str]]]) -> str:
    from .apply_patch import _add_content, _apply_hunks_to_text

    drafts: dict[str, Optional[str]] = {}
    originals: dict[str, Optional[bytes]] = {}
    undecodable: dict[str, UnicodeDecodeError] = {}
    errors: list[str] = []
    try:
        for op, raw_path, body in sections:
            if not raw_path.startswith("/"):
                errors.append(f"Error: path must be absolute: {raw_path}")
                continue
            path = posixpath.normpath(raw_path)
            if path not in originals:
                try:
                    originals[path] = fs.read_bytes(path)
                except FileNotFoundError:
                    originals[path] = None
                data = originals[path]
                try:
                    drafts[path] = None if data is None else data.decode("utf-8")
                except UnicodeDecodeError as exc:
                    # Enough to delete it; a write would replace its other bytes too.
                    drafts[path] = ""
                    undecodable[path] = exc
            if op == "add":
                if drafts[path] is not None:
                    errors.append(f"Error: Add File target already exists: {path}")
                else:
                    drafts[path] = _add_content(body)
            elif op == "update":
                if drafts[path] is None:
                    errors.append(f"Error: Update File target not found: {path}")
                    continue
                original = originals[path]
                if original is not None:
                    state = check_fresh(fs.machine, path, original)
                    if state != FRESH:
                        errors.append(stale_message(f"{fs.label}:{path}", state))
                        continue
                if path in undecodable:
                    errors.append(f"Error: {path} is not valid UTF-8 ({undecodable[path]}) and cannot be patched as text")
                    continue
                new_text, err, _, _ = _apply_hunks_to_text(drafts[path] or "", body, path)
                if err:
                    errors.append(err)
                else:
                    drafts[path] = new_text
            elif op == "delete":
                if drafts[path] is None:
                    errors.append(f"Error: Delete File target not found: {path}")
                else:
                    drafts[path] = None
                    undecodable.pop(path, None)
            else:
                errors.append(f"Error: unknown op {op!r} for {path}")
    except (OSError, ConnectionError) as exc:
        return f"Error reading patch targets on {fs.label}: {exc}"
    if errors:
        return "\n".join(errors)
    results: list[str] = []
    try:
        for path, text in drafts.items():
            if text is None:
                if originals[path] is not None:
                    fs.delete(path)
                    _emit(path, "delete")
                    results.append(f"Deleted {fs.label}:{path}")
                continue
            payload = text.encode("utf-8")
            fs.write_bytes(path, payload)
            mark_seen(fs.machine, path, payload)
            op = "add" if originals[path] is None else "update"
            _emit(path, op)
            results.append(f"{'Added' if op == 'add' else 'Updated'} {fs.label}:{path}")
    except (OSError, ConnectionError) as exc:
        results.append(f"Error: patch stopped part-way on {fs.label}: {exc}")
    return "\n".join(results)


# ---- discovery ----------------------------------------------------------


def _glob_regex(pattern: str) -> re.Pattern[str]:
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        elif pattern[i] == "[":
            close = pattern.find("]", i + 1)
            if close == -1:
                out.append(re.escape("["))
                i += 1
            else:
                body = pattern[i + 1:close].replace("\\", "\\\\")
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                i = close + 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _find_files(fs: RemoteFS, root: str, *, include_ignored: bool = False) -> tuple[list[tuple[float, str]], Optional[str]]:
    q = shlex.quote(root)
    prune = "" if include_ignored else r"\( -name .git -o -name node_modules -o -name .venv \) -prune -o "
    command = (
        f"if [ ! -d {q} ]; then exit 21; fi; "
        f"if find / -maxdepth 0 -printf '' >/dev/null 2>&1; then "
        f"find {q} {prune}-type f -printf '%T@\\t%p\\n'; "
        f"else find {q} {prune}-type f -exec stat -f '%m%t%N' {{}} +; fi"
    )
    code, out, err = fs.shell(command, timeout=120)
    if code == 21:
        return [], f"not a directory: {root}"
    if code not in (0, 1) and not out:
        return [], err.strip() or f"find exited {code}"
    rows: list[tuple[float, str]] = []
    for line in out.splitlines():
        stamp, _, path = line.partition("\t")
        try:
            rows.append((float(stamp), path))
        except ValueError:
            continue
    return rows, None


def glob(fs: RemoteFS, pattern: str, path: str | None, *, include_ignored: bool = False) -> str:
    root, err = resolve_remote(path, fs)
    if err:
        return err
    assert root is not None
    if pattern.startswith("/") or ".." in pattern.replace("\\", "/").split("/"):
        return (f"Error: pattern must be relative to `path` and must not "
                f"escape it, got {pattern!r}")
    if "**" in pattern and root in ("/", "/root", "/home"):
        return (f"Error: refusing recursive glob over {root!r}. Scope `path` "
                "to the specific project directory instead.")
    try:
        rows, error = _find_files(fs, root, include_ignored=include_ignored)
    except ConnectionError as exc:
        return f"Error: {exc}"
    if error:
        return f"Error: {error}"
    regex = _glob_regex(pattern)
    prefix = root.rstrip("/") + "/"
    matches = [(t, p) for t, p in rows
               if p.startswith(prefix) and regex.match(p[len(prefix):])]
    matches.sort(key=lambda row: row[0], reverse=True)
    paths = [p for _, p in matches]
    if not paths:
        return f"No matches for {pattern!r} under {fs.label}:{root}"
    if len(paths) > 500:
        return f"# {len(paths)} matches (showing 500 newest)\n" + "\n".join(paths[:500])
    return f"# {len(paths)} matches\n" + "\n".join(paths)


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
) -> str:
    root, err = resolve_remote(path, fs)
    if err:
        return err
    assert root is not None
    rg = ["rg", "--no-heading", "--color=never"]
    gr = ["grep", "-rE", "--exclude-dir=.git", "--exclude-dir=node_modules"]
    if case_insensitive:
        rg.append("-i")
        gr.append("-i")
    if fixed_strings:
        rg.append("-F")
        gr.append("-F")
    if multiline:
        rg.extend(["-U", "--multiline-dotall"])
    if file_type:
        rg.extend(["-t", file_type])
    if output_mode == "content":
        rg.extend(["-n", "--max-columns", "500", "--max-columns-preview"])
        gr.append("-n")
        if before_context is not None:
            b_val = str(max(0, int(before_context)))
            rg.extend(["-B", b_val])
            gr.extend(["-B", b_val])
        if after_context is not None:
            a_val = str(max(0, int(after_context)))
            rg.extend(["-A", a_val])
            gr.extend(["-A", a_val])
        if context_lines is not None and before_context is None and after_context is None:
            c_val = str(max(0, int(context_lines)))
            rg.extend(["-C", c_val])
            gr.extend(["-C", c_val])
    elif output_mode == "count":
        rg.append("-c")
        gr.append("-c")
    else:
        rg.append("-l")
        gr.append("-l")
    if glob_filter:
        rg += ["--glob", glob_filter]
        gr.append(f"--include={glob_filter}")
    rg += ["-e", pattern, "--", root]
    gr += ["-e", pattern, "--", root]
    rg_cmd = " ".join(shlex.quote(a) for a in rg)
    gr_cmd = " ".join(shlex.quote(a) for a in gr)
    max_lines = max(1, int(offset) + (500 if head_limit is None else max(1, int(head_limit))))
    command = (
        f"if command -v rg >/dev/null 2>&1; then {rg_cmd}; else {gr_cmd}; fi; "
        "rc=$?; exit $rc"
    )
    if max_lines <= 10000:
        command = (
            f"out=$(if command -v rg >/dev/null 2>&1; then {rg_cmd}; else {gr_cmd}; fi); "
            f"rc=$?; [ -n \"$out\" ] && printf '%s\\n' \"$out\" | head -n {max_lines}; exit $rc"
        )
    try:
        code, out, errtext = fs.shell(command, timeout=120)
    except ConnectionError as exc:
        return f"Error: {exc}"
    if code not in (0, 1):
        return f"Error: {errtext.strip() or f'grep exited {code}'}"
    lines = [ln for ln in out.split("\n") if ln]
    if output_mode == "count":
        lines = [ln for ln in lines if not ln.endswith(":0")]
    start = max(0, int(offset))
    cap = 500 if head_limit is None else max(1, int(head_limit))
    paged = lines[start : start + cap]
    if not paged:
        return "No matches"
    return "\n".join(paged)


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


def mesh_read(uri: str, offset: int, limit: int) -> str:
    """Read a file on a paired mesh computer via ``mesh://<node>/<project>/<path>``."""
    from . import read as local
    from ._edit_match import line_texts

    try:
        backend, target, canon = _mesh_backend(uri)
        if not target.rel_path:
            return f"Error: {canon} is a project root, not a file"
        text = backend.read_file(target.rel_path)
    except (ValueError, PermissionError, FileNotFoundError, ConnectionError, RuntimeError) as exc:
        return f"Error reading {uri}: {exc}"

    data = text.encode("utf-8", "replace")
    mark_seen(_MeshMachineRef(backend.machine_id), canon, data)
    lines = line_texts(text)
    return local.numbered_page(lines, offset, limit, shown=canon, path=target.rel_path)


def _local_mesh_actor_id(backend: MeshExecutionBackend) -> str:
    with contextlib.suppress(Exception):
        if hasattr(backend, "_get_store"):
            st = backend._get_store()
            if st is not None:
                return str(st.get_identity().node_id)
    return str(getattr(backend, "machine_id", "local") or "local")


def _supports_fencing_token(fn: Any) -> bool:
    """Return True if callable *fn* accepts a ``fencing_token`` keyword argument."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "fencing_token" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _lease_project_id(target: MeshTarget) -> str:
    """The project's own id, which write leases are keyed by: ``mesh://B/B:app`` and
    ``mesh://B/app`` name the same project, and both lease ``app``."""
    node_part, sep, project = target.project_id.partition(":")
    return project if sep and project and node_part == target.node_id else target.project_id


def _acquire_mesh_write_lease(
    backend: MeshExecutionBackend,
    target: MeshTarget,
    canon: str,
    *,
    ttl_s: float = 30.0,
) -> tuple[str | None, int | None, str | None]:
    """Acquire a short-lived distributed ResourceWriteLease for *target*, returning ``(holder_nid, fencing_token, err)``."""
    try:
        from openprogram.operations.mesh.continuity import get_mesh_continuity_hub
    except ImportError:
        return None, None, None
    try:
        holder_nid = _local_mesh_actor_id(backend)
        hub = get_mesh_continuity_hub()
        granted, lease = hub.acquire_resource_lease(
            _lease_project_id(target),
            target.rel_path,
            holder_nid,
            ttl_s=ttl_s,
            reason=f"mesh_tool:{canon}"[:128],
        )
        if not granted:
            return (
                None,
                None,
                f"Error: {canon} is write-locked by {lease.holder_node_id} (scope={lease.scope}, fencing_token={lease.fencing_token})",
            )
        return holder_nid, int(lease.fencing_token), None
    except Exception as exc:
        return None, None, f"Error acquiring mesh write lease for {canon}: {exc}"


def _release_mesh_write_lease(
    target: MeshTarget,
    holder_nid: str | None,
    fencing_token: int | None,
) -> None:
    if not holder_nid or fencing_token is None:
        return
    with contextlib.suppress(Exception):
        from openprogram.operations.mesh.continuity import get_mesh_continuity_hub

        get_mesh_continuity_hub().release_resource_lease(
            _lease_project_id(target),
            target.rel_path,
            holder_nid,
            fencing_token=fencing_token,
        )


def mesh_write(uri: str, content: str) -> str:
    """Write a file on a paired mesh computer enforcing read-before-edit on existing files."""
    lease_holder: str | None = None
    lease_tok: int | None = None
    target_for_release: MeshTarget | None = None
    try:
        backend, target, canon = _mesh_backend(uri, write=True)
        if not target.rel_path:
            return f"Error: mesh write URI must include a file path: {uri!r}"
        target_for_release = target
        mref = _MeshMachineRef(backend.machine_id)
        exists = False
        try:
            info = backend.stat_file(target.rel_path)
            exists = bool(info.get("exists", True))
            if exists and info.get("is_dir"):
                return f"Error: {canon} is a directory, not a file"
        except FileNotFoundError:
            exists = False
        before_bytes: bytes | None = None
        if exists:
            if hasattr(backend, "read_file_result"):
                res = backend.read_file_result(target.rel_path)
                if bool(res.get("truncated")):
                    return f"Error: refusing to overwrite truncated remote file {canon} (> 256 KiB limit)"
                cur_text = str(res.get("content") or "")
                expected_b = res.get("bytes")
                cand_bytes = cur_text.encode("utf-8", "replace")
                if isinstance(expected_b, int) and expected_b != len(cand_bytes):
                    return f"Error: refusing to overwrite DLP-redacted or binary remote file {canon}"
                before_bytes = cand_bytes
            else:
                cur_text = backend.read_file(target.rel_path)
                before_bytes = cur_text.encode("utf-8", "replace")
            state = check_fresh(mref, canon, before_bytes)
            if state != FRESH:
                return stale_message(canon, state)
        lease_holder, lease_tok, lease_err = _acquire_mesh_write_lease(backend, target, canon)
        if lease_err is not None:
            return lease_err
        from openprogram.state.store.snapshot.checkpoint.helpers import (
            checkpoint_after_mesh_edit,
            checkpoint_before_mesh_edit,
        )

        checkpoint_before_mesh_edit(canon, before_bytes)
        if lease_tok is not None and _supports_fencing_token(backend.write_file):
            backend.write_file(target.rel_path, content, fencing_token=lease_tok)
        else:
            backend.write_file(target.rel_path, content)
    except (ValueError, PermissionError, FileNotFoundError, ConnectionError, RuntimeError) as exc:
        return f"Error writing {uri}: {exc}"
    finally:
        if target_for_release is not None:
            _release_mesh_write_lease(target_for_release, lease_holder, lease_tok)

    payload = content.encode("utf-8")
    checkpoint_after_mesh_edit(
        canon,
        before_bytes=before_bytes,
        after_bytes=payload,
        operation="create" if before_bytes is None else "modify",
    )
    mark_seen(mref, canon, payload)
    _emit(canon, "write")
    return f"Wrote {len(payload)} bytes to {canon}"


def mesh_edit(
    uri: str,
    old_string: str,
    new_string: str,
    replace_all: bool = False,
) -> str:
    """Edit a file on a paired mesh computer enforcing read-before-edit freshness."""
    if old_string == new_string:
        return "Error: old_string and new_string are identical — nothing to change"
    lease_holder: str | None = None
    lease_tok: int | None = None
    target_for_release: MeshTarget | None = None
    try:
        backend, target, canon = _mesh_backend(uri, write=True)
        if not target.rel_path:
            return f"Error: mesh edit URI must include a file path: {uri!r}"
        target_for_release = target
        mref = _MeshMachineRef(backend.machine_id)
        if hasattr(backend, "read_file_result"):
            res = backend.read_file_result(target.rel_path)
            if bool(res.get("truncated")):
                return f"Error: refusing to edit truncated remote file {canon} (> 256 KiB limit)"
            text = str(res.get("content") or "")
            size = res.get("bytes")
            if isinstance(size, int) and size != len(text.encode("utf-8", "replace")):
                return f"Error: refusing to edit DLP-redacted or binary remote file {canon}"
        else:
            text = backend.read_file(target.rel_path)
        cur_bytes = text.encode("utf-8", "replace")
        state = check_fresh(mref, canon, cur_bytes)
        if state != FRESH:
            return stale_message(canon, state)

        from ._edit_match import format_line_list, format_not_found_diagnostic, plan_edit

        match = plan_edit(text, old_string, new_string, replace_all)
        if match.status == "not_found":
            diag = format_not_found_diagnostic(text, old_string)
            base_err = f"Error: old_string not found in {canon}"
            return f"{base_err}\n{diag}" if diag else base_err
        if match.status == "ambiguous":
            where = f" after normalizing {' and '.join(match.normalizations)}" if match.normalizations else ""
            at_lines = format_line_list(match.line_numbers, match.count)
            return (
                f"Error: old_string occurs {match.count} times in {canon}{at_lines}{where}. "
                "Add surrounding context to make it unique, or set replace_all=true."
            )
        assert match.new_text is not None
        lease_holder, lease_tok, lease_err = _acquire_mesh_write_lease(backend, target, canon)
        if lease_err is not None:
            return lease_err
        from openprogram.state.store.snapshot.checkpoint.helpers import (
            checkpoint_after_mesh_edit,
            checkpoint_before_mesh_edit,
        )

        checkpoint_before_mesh_edit(canon, cur_bytes)
        if lease_tok is not None and _supports_fencing_token(backend.write_file):
            backend.write_file(target.rel_path, match.new_text, fencing_token=lease_tok)
        else:
            backend.write_file(target.rel_path, match.new_text)
    except (ValueError, PermissionError, FileNotFoundError, ConnectionError, RuntimeError) as exc:
        return f"Error editing {uri}: {exc}"
    finally:
        if target_for_release is not None:
            _release_mesh_write_lease(target_for_release, lease_holder, lease_tok)

    new_payload = match.new_text.encode("utf-8")
    checkpoint_after_mesh_edit(
        canon,
        before_bytes=cur_bytes,
        after_bytes=new_payload,
        operation="modify",
    )
    mark_seen(mref, canon, new_payload)
    _emit(canon, "edit")
    replaced = match.count
    return f"Edited {canon} ({replaced} replacement{'s' if replaced != 1 else ''}{match.note()})"


def mesh_apply_patch(sections: list[tuple[str, str, list[str]]]) -> str:
    """Apply multi-file add/update/delete patch targeting ``mesh://<node>/<project>/<path>`` URIs."""
    # The limit of the computer that receives the write, checked here before any file changes.
    from openprogram.operations.mesh.remote_ops import _MAX_WRITE_BYTES

    from .apply_patch import _add_content, _apply_hunks_to_text

    if not sections:
        return "Error: empty patch"
    for _op, raw_path, _body in sections:
        if raw_path and not is_mesh_uri(raw_path):
            return f"Error: mesh_apply_patch requires mesh:// URI, got {raw_path!r}"

    drafts: dict[str, Optional[str]] = {}
    originals: dict[str, Optional[bytes]] = {}
    targets: dict[str, tuple[MeshExecutionBackend, MeshTarget]] = {}
    order: list[str] = []
    errors: list[str] = []

    try:
        for op, raw_path, body in sections:
            if not raw_path:
                errors.append("Error: empty mesh path in patch")
                continue
            backend, target, canon = _mesh_backend(raw_path, write=True)
            if not target.rel_path:
                errors.append(f"Error: mesh patch target must include a file path: {canon}")
                continue
            targets[canon] = (backend, target)
            if canon not in order:
                order.append(canon)
            mref = _MeshMachineRef(backend.machine_id)
            if canon not in originals:
                exists = False
                try:
                    info = backend.stat_file(target.rel_path)
                    exists = bool(info.get("exists", True))
                    if exists and info.get("is_dir"):
                        errors.append(f"Error: {canon} is a directory, not a file")
                        continue
                except FileNotFoundError:
                    exists = False
                if not exists:
                    originals[canon] = None
                    drafts[canon] = None
                else:
                    if hasattr(backend, "read_file_result"):
                        res = backend.read_file_result(target.rel_path)
                        if bool(res.get("truncated")):
                            errors.append(f"Error: refusing to patch truncated remote file {canon} (> 256 KiB limit)")
                            continue
                        cur_text = str(res.get("content") or "")
                        expected_b = res.get("bytes")
                        cur_bytes = cur_text.encode("utf-8", "replace")
                        if isinstance(expected_b, int) and expected_b != len(cur_bytes):
                            errors.append(f"Error: refusing to patch DLP-redacted or binary remote file {canon}")
                            continue
                    else:
                        cur_text = backend.read_file(target.rel_path)
                        cur_bytes = cur_text.encode("utf-8", "replace")
                    originals[canon] = cur_bytes
                    drafts[canon] = cur_text

            if op == "add":
                if drafts[canon] is not None:
                    errors.append(f"Error: Add File target already exists: {canon}")
                else:
                    added = _add_content(body)
                    if len(added.encode("utf-8")) > _MAX_WRITE_BYTES:
                        errors.append(f"Error: {canon} exceeds max write size {_MAX_WRITE_BYTES} bytes")
                    else:
                        drafts[canon] = added
            elif op == "update":
                if drafts[canon] is None:
                    errors.append(f"Error: Update File target not found: {canon}")
                    continue
                original = originals[canon]
                if original is not None:
                    state = check_fresh(mref, canon, original)
                    if state != FRESH:
                        errors.append(stale_message(canon, state))
                        continue
                new_text, err, _, _ = _apply_hunks_to_text(drafts[canon] or "", body, canon)
                if err:
                    errors.append(err)
                elif len(new_text.encode("utf-8")) > _MAX_WRITE_BYTES:
                    errors.append(f"Error: {canon} exceeds max write size {_MAX_WRITE_BYTES} bytes")
                else:
                    drafts[canon] = new_text
            elif op == "delete":
                if drafts[canon] is None:
                    errors.append(f"Error: Delete File target not found: {canon}")
                else:
                    original = originals[canon]
                    if original is not None:
                        state = check_fresh(mref, canon, original)
                        if state != FRESH:
                            errors.append(stale_message(canon, state))
                            continue
                    drafts[canon] = None
            else:
                errors.append(f"Error: unknown op {op!r} for {canon}")
    except (ValueError, PermissionError, FileNotFoundError, ConnectionError, RuntimeError) as exc:
        return f"Error applying mesh patch: {exc}"

    if errors:
        return "\n".join(errors)

    from openprogram.state.store.snapshot.checkpoint.helpers import (
        checkpoint_after_mesh_edit,
        checkpoint_before_mesh_edit,
    )

    def _journal_unchanged(canon: str) -> None:
        """The patch left this file as it was: undo has nothing to put back."""
        orig = originals[canon]
        checkpoint_after_mesh_edit(
            canon,
            before_bytes=orig,
            after_bytes=orig,
            operation="modify" if orig is not None else "delete",
        )

    results: list[str] = []
    committed: list[str] = []
    pending_before: str | None = None
    acquired_leases: list[tuple[MeshTarget, str, int]] = []
    tokens_by_canon: dict[str, int] = {}
    try:
        for canon in sorted(order):
            backend, target = targets[canon]
            holder_nid, ftok, lease_err = _acquire_mesh_write_lease(backend, target, canon)
            if lease_err is not None:
                return lease_err
            if holder_nid and ftok is not None:
                acquired_leases.append((target, holder_nid, ftok))
                tokens_by_canon[canon] = ftok
        for canon in order:
            backend, target = targets[canon]
            mref = _MeshMachineRef(backend.machine_id)
            text = drafts[canon]
            orig = originals[canon]
            ftok = tokens_by_canon.get(canon)
            if text is None:
                if orig is not None:
                    checkpoint_before_mesh_edit(canon, orig)
                    pending_before = canon
                    if ftok is not None and _supports_fencing_token(backend.delete_file):
                        backend.delete_file(target.rel_path, fencing_token=ftok)
                    else:
                        backend.delete_file(target.rel_path)
                    committed.append(canon)
                    pending_before = None
                    checkpoint_after_mesh_edit(
                        canon,
                        before_bytes=orig,
                        after_bytes=None,
                        operation="delete",
                    )
                    _emit(canon, "delete")
                    results.append(f"Deleted {canon}")
                continue
            payload = text.encode("utf-8")
            checkpoint_before_mesh_edit(canon, orig)
            pending_before = canon
            if ftok is not None and _supports_fencing_token(backend.write_file):
                backend.write_file(target.rel_path, text, fencing_token=ftok)
            else:
                backend.write_file(target.rel_path, text)
            committed.append(canon)
            pending_before = None
            op_kind = "create" if orig is None else "modify"
            checkpoint_after_mesh_edit(
                canon,
                before_bytes=orig,
                after_bytes=payload,
                operation=op_kind,
            )
            mark_seen(mref, canon, payload)
            _emit(canon, "add" if orig is None else "update")
            results.append(f"{'Added' if orig is None else 'Updated'} {canon}")
    except (ValueError, PermissionError, FileNotFoundError, ConnectionError, RuntimeError) as exc:
        if pending_before is not None:
            _journal_unchanged(pending_before)
        rollback_errors: list[str] = []
        for prev_canon in reversed(committed):
            prev_backend, prev_target = targets[prev_canon]
            prev_orig = originals[prev_canon]
            prev_mref = _MeshMachineRef(prev_backend.machine_id)
            prev_tok = tokens_by_canon.get(prev_canon)
            try:
                if prev_orig is None:
                    if prev_tok is not None and _supports_fencing_token(prev_backend.delete_file):
                        prev_backend.delete_file(prev_target.rel_path, fencing_token=prev_tok)
                    else:
                        prev_backend.delete_file(prev_target.rel_path)
                else:
                    if prev_tok is not None and _supports_fencing_token(prev_backend.write_file):
                        prev_backend.write_file(prev_target.rel_path, prev_orig.decode("utf-8", "replace"), fencing_token=prev_tok)
                    else:
                        prev_backend.write_file(prev_target.rel_path, prev_orig.decode("utf-8", "replace"))
                    mark_seen(prev_mref, prev_canon, prev_orig)
                _journal_unchanged(prev_canon)
            except Exception as rb_exc:
                rollback_errors.append(f"{prev_canon}: {rb_exc}")
        if rollback_errors:
            return f"Error: mesh patch failed ({exc}); rollback incomplete ({'; '.join(rollback_errors)})"
        return f"Error: mesh patch failed and rolled back cleanly: {exc}"
    finally:
        for lease_target, holder_nid, ftok in acquired_leases:
            _release_mesh_write_lease(lease_target, holder_nid, ftok)
    return "\n".join(results)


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
) -> str:
    """Search files inside a paired mesh project via ``mesh://`` URI."""
    from .grep import _matches_file_type

    try:
        backend, target, canon = _mesh_backend(uri)
        eff_pat = str(pattern)
        matches = backend.grep_files(
            eff_pat,
            target.rel_path,
            fixed_strings=bool(fixed_strings),
            case_insensitive=bool(case_insensitive),
            glob_filter=str(glob_filter or ""),
            file_type=str(file_type or ""),
            context_lines=max(0, min(10, int(context_lines or 0))),
            max_matches=500 if output_mode != "content" or head_limit is None else min(500, max(1, int(offset or 0) + int(head_limit))),
        )
    except (ValueError, PermissionError, FileNotFoundError, ConnectionError, RuntimeError) as exc:
        return f"Error grepping {uri}: {exc}"

    filtered: list[tuple[str, int, str, str]] = []
    for m in matches:
        if not isinstance(m, dict):
            continue
        rel = str(m.get("path") or "").lstrip("/")
        if glob_filter and not (
            fnmatch.fnmatch(rel, glob_filter) or fnmatch.fnmatch(posixpath.basename(rel), glob_filter)
        ):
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
        return "No matches"
    start = max(0, int(offset))
    cap = 500 if head_limit is None else max(1, int(head_limit))
    if output_mode == "content":
        rows = [
            f"{m_uri}-{ln}-{txt}" if mkind == "context" else f"{m_uri}:{ln}:{txt}"
            for m_uri, ln, txt, mkind in filtered
        ]
        paged = rows[start : start + cap]
        return "\n".join(paged) if paged else "No matches"
    if output_mode == "count":
        counts: dict[str, int] = {}
        for m_uri, _ln, _txt, mkind in filtered:
            if mkind == "context":
                continue
            counts[m_uri] = counts.get(m_uri, 0) + 1
        rows = [f"{m_uri}:{cnt}" for m_uri, cnt in counts.items()]
        paged = rows[start : start + cap]
        return "\n".join(paged) if paged else "No matches"
    seen_files = list(dict.fromkeys(m_uri for m_uri, _ln, _txt, mkind in filtered if mkind != "context"))
    if not seen_files:
        seen_files = list(dict.fromkeys(m_uri for m_uri, _ln, _txt, _mk in filtered))
    paged = seen_files[start : start + cap]
    return "\n".join(paged) if paged else "No matches"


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

    regex = _glob_regex(raw_pat)
    base_rel = target.rel_path
    q: deque[tuple[str, int]] = deque([(base_rel, 0)])
    matched_uris: list[str] = []
    dirs_visited = 0

    try:
        while q and dirs_visited < 500:
            cur_dir, depth = q.popleft()
            dirs_visited += 1
            entries = backend.list_files(cur_dir)
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or "")
                skip_names = {".", ".."} if include_ignored else {".", "..", ".git", "node_modules", ".venv"}
                if (
                    not name
                    or name in skip_names
                    or "/" in name
                    or "\\" in name
                    or name.startswith("/")
                ):
                    continue
                child_rel = f"{cur_dir}/{name}" if cur_dir else name
                if entry.get("is_dir"):
                    if depth < 8:
                        q.append((child_rel, depth + 1))
                    continue
                rel_to_base = (
                    child_rel[len(base_rel) + 1 :]
                    if base_rel and child_rel.startswith(f"{base_rel}/")
                    else child_rel
                )
                if regex.match(rel_to_base):
                    try:
                        matched_uris.append(format_mesh_uri(target.node_id, target.project_id, child_rel))
                    except ValueError:
                        continue
    except (ValueError, PermissionError, FileNotFoundError, ConnectionError, RuntimeError) as exc:
        return f"Error globbing {uri}: {exc}"

    matched_uris = sorted(set(matched_uris))
    if not matched_uris:
        return f"No matches for {pattern!r} under {canon}"
    if len(matched_uris) > 500:
        return f"# {len(matched_uris)} matches (showing 500)\n" + "\n".join(matched_uris[:500])
    return f"# {len(matched_uris)} matches\n" + "\n".join(matched_uris)


__all__ = [
    "apply_patch",
    "edit",
    "glob",
    "grep",
    "is_mesh_uri",
    "list_dir",
    "mesh_apply_patch",
    "mesh_edit",
    "mesh_glob",
    "mesh_grep",
    "mesh_list_dir",
    "mesh_read",
    "mesh_write",
    "read",
    "remote_target",
    "resolve_remote",
    "set_mesh_backend_factory",
    "set_mesh_uri_auth_context",
    "write",
]
