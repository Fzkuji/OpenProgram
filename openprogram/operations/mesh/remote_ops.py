"""Project-confined multi-computer filesystem ops, audited remote exec & atomic session handoff."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

from openprogram.host._platform.filesystem import drive_path, is_directory_link, renamed_by_windows
from openprogram.host._platform.process_ownership import ProcessTreeOwner, run_with_deadline
from openprogram.host._platform.ripgrep import ripgrep
from openprogram.operations.mesh.coordinator import _MAX_HOPS, MeshCoordinator, MeshCoordinatorError
from openprogram.state.files.search_scope import SearchScope, SearchTimeout, file_type_endings, rg_file_type
from openprogram.state.files.text_encoding import (
    NOT_UTF_8, UNKNOWN, UndecodableText, UnwritableText, decoded, decoded_or_none, file_text, shown_text,
)
from openprogram.state.mesh_state import MeshStateStore

_log = logging.getLogger(__name__)

_NOT_IN_A_WINDOWS_NAME = re.compile(r'[<>"|?*\x01-\x1f]')
_MAX_READ_BYTES = 524_288  # 512 KiB
_MAX_WRITE_BYTES = 524_288  # 512 KiB
_MAX_LIST_ENTRIES = 500
_MAX_FOUND_FILES = 5_000
_GREP_SECONDS = 15.0
_MAX_GREP_FILE_BYTES = 2 * 1024 * 1024  # Without ripgrep.
_MAX_GREP_MATCHES = 500
_MAX_EXEC_OUTPUT_BYTES = 131_072  # 128 KiB
_MAX_PATCH_BYTES = 524_288  # 512 KiB
_MAX_GREP_PATTERN_LEN = 256
_MAX_HANDOFF_MESSAGES = 500
_MAX_GIT_BUNDLE_BYTES = 1024 * 1024  # 1 MiB binary (~1.33 MiB base64 fits inside P2P UDP RPC)
_SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,126}$")
_NESTED_QUANTIFIER_RE = re.compile(
    r"\((?:[^()\\]|\\.)*(?:[+*]|\{\d+,\s*\d*\})(?:[^()\\]|\\.)*\)\s*(?:[+*?]|\{\d+)"
)
_GIT_HARDENING_FLAGS = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "diff.external=",
)
_SAFE_ENV_KEYS = frozenset({"PATH", "HOME", "LANG", "TERM", "TMPDIR", "TEMP", "TMP", "USER", "LOGNAME", "SHELL"})
#: What Windows programs need to start and to find their own folders: the
#: system's names, never a secret.
_WINDOWS_ENV_KEYS = frozenset({
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "OS", "PROCESSOR_ARCHITECTURE",
    "NUMBER_OF_PROCESSORS", "USERNAME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA",
    "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
    "COMMONPROGRAMFILES",
})


def _audit_event(
    *,
    action: str,
    outcome: str = "success",
    actor_principal: str | None = None,
    resource: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    try:
        from openprogram.state.audit_chain import get_audit_chain_store

        get_audit_chain_store().append(
            category="mesh",
            action=action,
            outcome=outcome,
            actor_principal=actor_principal,
            workspace_id="default",
            resource=resource,
            metadata=metadata or {},
        )
    except Exception:
        _log.debug("mesh audit chain write skipped", exc_info=True)


def audit_denied_remote_op(kind: str, *, origin_node_id: str, detail: str) -> None:
    """Record a hash-chained security audit entry when a mesh peer lacks permission."""
    _audit_event(
        action=f"mesh.{kind}",
        outcome="denied",
        actor_principal=f"peer/{origin_node_id}",
        resource=detail[:256],
        metadata={"origin_node_id": origin_node_id, "detail": detail[:256]},
    )


def _scrub_dlp(text: str, *, allow_block: bool = True) -> str:
    try:
        from openprogram.state.safeguards.dlp import get_dlp_engine

        dec = get_dlp_engine().inspect_text(text, workspace_id="default")
        if allow_block and dec.blocked:
            raise PermissionError("mesh output blocked by workspace DLP policy")
        return dec.sanitized_text
    except PermissionError:
        raise
    except Exception:
        return text


def _scrubbed_exec_env() -> dict[str, str]:
    clean: dict[str, str] = {}
    safe = _SAFE_ENV_KEYS | _WINDOWS_ENV_KEYS if sys.platform == "win32" else _SAFE_ENV_KEYS
    for k, v in os.environ.items():
        ku = k.upper()
        if ku in safe or ku.startswith("LC_"):
            clean[k] = v
    return clean


def _resolve_local_project_root(store: MeshStateStore, project_id: str) -> tuple[dict[str, Any], Path]:
    proj = store.get_local_project(project_id)
    if proj is None:
        raise FileNotFoundError(f"local project not found: {project_id!r}")
    workdir = str(proj.get("workdir") or "").strip()
    if not workdir:
        raise PermissionError(f"local project {project_id!r} has no configured workdir")
    root = Path(workdir)
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"project workdir does not exist: {workdir!r}")
    return proj, root.resolve(strict=True)


def _refused_by_windows(rel_path: str) -> str | None:
    """Why this computer cannot hold a file under ``rel_path`` as written, or ``None``; always ``None`` on POSIX."""
    if reason := renamed_by_windows(rel_path):
        return reason
    if os.name == "nt" and _NOT_IN_A_WINDOWS_NAME.search(rel_path):
        return f"Windows does not allow the file name {rel_path!r}"
    return None


def _resolve_confined_path(
    root_real: Path, rel_path: str, *, allow_missing_leaf: bool = False, exact: bool = False,
) -> Path:
    """``rel_path`` below ``root_real``, or ``PermissionError``. ``exact`` keeps spaces around the name."""
    raw = str(rel_path or "")
    if not exact:
        raw = raw.strip()
    if "\x00" in raw:
        raise PermissionError("NUL byte forbidden in mesh file path")
    if not raw or raw == ".":
        return root_real
    rel = Path(raw)
    if rel.is_absolute() or ".." in rel.parts:
        raise PermissionError(f"path traversal outside project root is forbidden: {rel_path!r}")
    if reason := _refused_by_windows(raw):
        raise PermissionError(reason)

    cur = root_real
    parts = rel.parts
    for idx, part in enumerate(parts):
        if part in ("", "."):
            continue
        if part == ".." or part.lower() == ".git":
            raise PermissionError(f"forbidden path component in mesh file path: {rel_path!r}")
        cur = cur / part
        if is_directory_link(cur):
            raise PermissionError(f"symlink escape check blocked symlink component: {rel_path!r}")
        is_last = idx == len(parts) - 1
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            st = None
        if st is not None:
            if stat.S_ISLNK(st.st_mode):
                raise PermissionError(f"symlink escape check blocked symlink component: {rel_path!r}")
            resolved = cur.resolve(strict=True)
            if resolved != root_real and root_real not in resolved.parents:
                raise PermissionError(f"resolved path escapes project root: {rel_path!r}")
            # Windows opens a folder by its 8.3 name too: GIT~1 is .git.
            if ".git" in (p.lower() for p in resolved.relative_to(root_real).parts):
                raise PermissionError(f"forbidden path component in mesh file path: {rel_path!r}")
        elif not (allow_missing_leaf and is_last):
            if not allow_missing_leaf:
                raise FileNotFoundError(f"path not found: {rel_path!r}")
    resolved_final = cur.resolve(strict=False)
    if resolved_final != root_real and root_real not in resolved_final.parents:
        raise PermissionError(f"resolved path escapes project root: {rel_path!r}")
    return cur


def _text_to_send(data: bytes) -> tuple[str, str]:
    """The text of a file, whole for UTF-8 and without the byte order mark of another encoding, and that encoding."""
    text, encoding = shown_text(data)
    return (data.decode("utf-8") if encoding == "utf-8" else text), encoding


def _in_form_of(data: bytes | None, text: str) -> bytes:
    """``text`` for the file that holds ``data``, in its encoding. ``UnwritableText`` when that cannot hold it."""
    try:
        there = file_text(data or b"")
    except UndecodableText:
        return text.encode("utf-8")
    held = text if there.encoding == "utf-8" else there.encoded(text.removeprefix("\ufeff") if there.mark else text)
    return held if isinstance(held, bytes) else held.encode("utf-8")


def _check_expected(path: str, data: bytes | None, after: bytes | None, expected: str | None) -> None:
    """Refuse the change of a file from ``data`` to ``after`` when its text is not the ``expected`` one, or when
    that text, written again to undo the change, would not give ``data``."""
    from openprogram.host.machines.remote import version

    if expected is None:
        return
    before = None if data is None else _text_to_send(data)[0]
    if version(None if before is None else before.encode("utf-8")) != expected:
        raise ValueError(f"{path} changed meanwhile; nothing was written. Read it again before changing it")
    if before is not None and _in_form_of(after, before) != data:
        raise ValueError(f"{path} would lose its encoding, and the change could not be undone; nothing was changed. "
                         "Convert the file to UTF-8 with a command first")


def _write_text(target: Path, path: str, text: str, expected: str | None) -> None:
    """Give a file ``text`` in the encoding it has. Its mode stays; a hard link is refused."""
    from openprogram.runtime.permissions.approvals.file_state import fingerprint, write_checked_atomic

    if target.is_dir():
        raise ValueError(f"{path} is a directory, not a file")
    target.parent.mkdir(parents=True, exist_ok=True)
    state = fingerprint(str(target))
    data = None if state.get("missing") else target.read_bytes()
    try:
        after = _in_form_of(data, text)
        if after != data:  # A write whose answer was lost comes again.
            _check_expected(path, data, after, expected)
            write_checked_atomic(str(target), after, expected_state=state, source_state={})
    except UnwritableText as exc:
        raise ValueError(f"{path} {exc}") from exc


_SAFE_GREP_FILETYPE_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")
_UNREADABLE = "Some files or folders could not be read on that computer and were not searched."


def _grep_with_rg(
    root_real: Path,
    target: Path,
    pattern: str,
    *,
    fixed_strings: bool = False,
    case_insensitive: bool = False,
    glob_filter: str = "",
    file_type: str = "",
    context_lines: int = 0,
    head_limit: int | None = None,
    offset: int = 0,
    include_ignored: bool = False,
    without: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], str] | None:
    """The matches as ripgrep finds them and why files were left out, ``None`` where it cannot run.

    ``without`` are files, from ``target``.
    """
    rg_bin = ripgrep()
    if not rg_bin:
        return None
    cmd = [
        rg_bin,
        "--json",
        "--line-number",
        "--max-columns",
        "500",
    ]
    if fixed_strings:
        cmd.append("-F")
    if case_insensitive:
        cmd.append("-i")
    if context_lines > 0:
        cmd.extend(["-C", str(min(10, int(context_lines)))])
    folder = str(target) if target.is_dir() else None
    scope = _search_scope(target, glob_filter, include_ignored) if folder else None
    if file_type:
        cmd.extend(rg_file_type(file_type))
    try:
        with contextlib.nullcontext(["--no-config", "--color=never"]) if scope is None else scope.rg_options() as covering:
            proc = run_with_deadline(
                [*cmd, *covering, "--", pattern, "." if folder else str(target)],
                encoding="utf-8", errors="replace",
                text=True,
                cwd=folder,
                env=_scrubbed_exec_env(),
                timeout=_GREP_SECONDS,
            )
    except (OSError, subprocess.SubprocessError):
        return None
    # rg also ends with 2 when it searched everything but a file or folder that this account may not open.
    # Its summary is not written when it refused the pattern or could not start the search.
    if proc.returncode not in (0, 1) and '"type":"summary"' not in (proc.stdout or ""):
        return None
    incomplete = "" if proc.returncode in (0, 1) else _UNREADABLE

    match_cap = _MAX_GREP_MATCHES if head_limit is None else max(1, min(_MAX_GREP_MATCHES, max(0, int(offset)) + max(1, int(head_limit))))
    collected: list[dict[str, Any]] = []
    match_count = 0
    for raw_line in (proc.stdout or "").splitlines():
        if not raw_line:
            continue
        try:
            ev = json.loads(raw_line)
        except ValueError:
            continue
        etype = ev.get("type")
        if etype not in {"match", "context"}:
            continue
        data = ev.get("data") or {}
        path_txt = str(((data.get("path") or {}).get("text")) or "").strip()
        if not path_txt:
            continue
        if scope is not None and (not scope.covers(path_txt) or _slashed(path_txt) in without):
            continue
        try:
            rel_p = (target / path_txt if folder else Path(path_txt)).resolve()
            if not rel_p.is_relative_to(root_real):
                continue
            rel_str = rel_p.relative_to(root_real).as_posix()
        except (OSError, ValueError):
            continue
        if any(part == ".git" for part in Path(rel_str).parts):
            continue
        if etype == "match":
            if match_count >= match_cap:
                break
            match_count += 1
        elif len(collected) >= match_cap * 4:
            continue
        line_no = int(data.get("line_number") or 0)
        line = data.get("lines") or {}
        # A line that is not UTF-8 comes as its bytes.
        line_txt = (str(line.get("text") or "") if "bytes" not in line
                    else _in_encoding_of(rel_p, base64.b64decode(line["bytes"]))).rstrip("\r\n")
        collected.append({
            "path": rel_str,
            "line": line_no,
            "kind": etype,
            "text": _scrub_dlp(line_txt[:240], allow_block=False),
        })
    return collected, incomplete


def _text_of(data: bytes) -> str | None:
    """The text of a file in the encoding it states, in UTF-8 or in the system's code page; ``None`` for other data."""
    try:
        text = file_text(data).text
    except UndecodableText:
        return decoded_or_none(data)
    return None if "\0" in text else text


def _in_encoding_of(path: Path, line: bytes) -> str:
    """A line of the file at ``path`` that is not UTF-8, as text."""
    try:
        with path.open("rb") as stream:
            return line.decode(file_text(stream.read(_MAX_GREP_FILE_BYTES)).encoding, "replace")
    except (OSError, UndecodableText):
        return decoded(line)


def _slashed(path: str) -> str:
    return path.replace(os.sep, "/").removeprefix("./")


def _not_utf_8(target: Path, glob_filter: str, file_type: str, include_ignored: bool) -> list[str]:
    """The covered files under the folder ``target`` with bytes that are not UTF-8, which ripgrep reads as such."""
    rg_bin = ripgrep()
    if not rg_bin or not target.is_dir():
        return []
    scope = _search_scope(target, glob_filter, include_ignored)
    try:
        with scope.rg_options() as covering:
            listed = run_with_deadline(
                [rg_bin, "-l", "--null", *covering, *(rg_file_type(file_type) if file_type else []),
                 "--", NOT_UTF_8, "."],
                encoding="utf-8", errors="replace", text=True, cwd=str(target), env=_scrubbed_exec_env(),
                timeout=_GREP_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted(name for name in map(_slashed, (listed.stdout or "").split("\0")) if name and scope.covers(name))


def _grep_with_walk(
    root: Path, target: Path, rx: re.Pattern[str], *, glob_filter: str, file_type: str, context_lines: int,
    include_ignored: bool, only: list[str] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """The matches where ripgrep cannot run, or in the files ``only``, and why files were left out, if any were."""
    scope = _search_scope(target, glob_filter, include_ignored)
    names = (iter([target]) if not target.is_dir() else
             (target / name for name in (scope.walk(_GREP_SECONDS) if only is None else only)
              if not file_type or name.lower().endswith(file_type_endings(file_type))))
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    until = time.monotonic() + _GREP_SECONDS
    rows: list[dict[str, Any]] = []
    matches = too_large = 0
    while True:
        try:
            path = next(names, None)
        except SearchTimeout:
            path = target
            until = 0
        if path is None:
            break
        if time.monotonic() > until:
            return rows, f"The search stopped after {_GREP_SECONDS:.0f} seconds; name a smaller folder."
        try:
            fd = os.open(path, open_flags)
        except OSError:
            continue
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                continue
            if info.st_size > _MAX_GREP_FILE_BYTES:
                too_large += 1
                continue
            text = _text_of(stream.read())
        # Lines end where they do for ripgrep: ``splitlines`` also ends one at a form feed.
        lines = [line.removesuffix("\r") for line in (text or "").split("\n")]
        if not lines[-1]:
            lines.pop()
        found = {number for number, line in enumerate(lines) if rx.search(line)}
        shown = {near for number in found
                 for near in range(max(0, number - context_lines), min(len(lines), number + context_lines + 1))}
        for number in sorted(shown):
            if number in found:
                if matches >= _MAX_GREP_MATCHES:
                    return rows, ""
                matches += 1
            rows.append({
                "path": path.relative_to(root).as_posix(),
                "line": number + 1,
                "kind": "match" if number in found else "context",
                "text": _scrub_dlp(lines[number][:240], allow_block=False),
            })
    if too_large:
        return rows, (f"Files over {_MAX_GREP_FILE_BYTES // 1024 ** 2} MB were not searched ({too_large} of them): "
                      "ripgrep could not search on that computer.")
    return rows, ""


def _search_scope(target: Path, glob_filter: str, include_ignored: bool) -> SearchScope:
    glob = str(glob_filter or "").strip()
    if ".." in glob.replace("\\", "/").split("/"):
        glob = ""
    return SearchScope(str(target), glob, include_ignored=include_ignored)


def _find_files(root: Path, target: Path, pattern: str, *, include_ignored: bool) -> list[str]:
    """The files under ``target`` that a glob matches, newest first, as paths from ``root``."""
    scope = _search_scope(target, pattern, include_ignored)
    if not scope.valid:
        raise ValueError(f"invalid glob pattern {pattern!r}")
    found: list[tuple[float, str]] = []
    try:
        for name in scope.files():
            with contextlib.suppress(OSError):
                found.append(((target / name).stat().st_mtime, (target / name).relative_to(root).as_posix()))
    except SearchTimeout:
        raise ValueError("listing this folder takes too long; name a smaller one") from None
    found.sort(key=lambda row: (-row[0], row[1]))
    return [path for _mtime, path in found[:_MAX_FOUND_FILES]]


def _safe_mesh_lsp_rel(raw_uri: str, root_real: Path) -> str:
    clean_uri = str(raw_uri or "").strip()
    if not clean_uri:
        return "?"
    if clean_uri.lower().startswith("file:"):
        try:
            from openprogram.host.lsp.client import uri_to_path

            resolved = Path(uri_to_path(clean_uri)).resolve()
            if resolved.is_relative_to(root_real):
                return resolved.relative_to(root_real).as_posix()
            return f"external:{resolved.name or '?'}"
        except Exception:
            return f"external:{Path(clean_uri).name or '?'}"
    tail = clean_uri.split(":", 1)[-1].rstrip("/")
    base = Path(tail).name if tail else "symbol"
    return f"external:{base[:64] or 'symbol'}"


def _sanitize_code_graph_value(val: Any, *, _depth: int = 0) -> Any:
    if _depth >= 6:
        return val
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for k, v in val.items():
            if k in {"snippet", "docstring", "signature", "summary", "text"} and isinstance(v, str):
                out[k] = _scrub_dlp(v, allow_block=False)
            else:
                out[k] = _sanitize_code_graph_value(v, _depth=_depth + 1)
        return out
    if isinstance(val, list):
        return [_sanitize_code_graph_value(item, _depth=_depth + 1) for item in val]
    return val


def _sanitize_lsp_document_symbols(
    items: Any,
    root_real: Path,
    *,
    _depth: int = 0,
    _budget: list[int] | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(items, (list, tuple)) or _depth > 6:
        return []
    rem = _budget if _budget is not None else [120]
    out: list[dict[str, Any]] = []
    for raw in items:
        if rem[0] <= 0:
            break
        if not isinstance(raw, dict):
            continue
        rem[0] -= 1
        entry: dict[str, Any] = {
            "name": _scrub_dlp(str(raw.get("name") or "?"), allow_block=False)[:240],
            "kind": int(raw.get("kind") or 0),
        }
        detail = str(raw.get("detail") or "").strip()
        if detail:
            entry["detail"] = _scrub_dlp(detail[:240], allow_block=False)
        for rk in ("range", "selectionRange"):
            if isinstance(raw.get(rk), dict):
                entry[rk] = raw[rk]
        loc = raw.get("location")
        if isinstance(loc, dict):
            loc_copy: dict[str, Any] = {"uri": _safe_mesh_lsp_rel(str(loc.get("uri") or ""), root_real)}
            if isinstance(loc.get("range"), dict):
                loc_copy["range"] = loc["range"]
            entry["location"] = loc_copy
        children = raw.get("children")
        if isinstance(children, (list, tuple)) and children and _depth < 6 and rem[0] > 0:
            entry["children"] = _sanitize_lsp_document_symbols(
                children,
                root_real,
                _depth=_depth + 1,
                _budget=rem,
            )
        out.append(entry)
    return out


def execute_local_code_graph_op(
    store: MeshStateStore,
    *,
    project_id: str,
    cg_action: str,
    query: str = "",
    path: str = "",
    kind: str | None = None,
    depth: int = 2,
    limit: int = 50,
    changed_files: list[str] | tuple[str, ...] | None = None,
    origin_node_id: str | None = None,
) -> dict[str, Any]:
    """Run project-confined RepoCodeIndex symbol/call-graph/semantic queries on the owning host."""
    from openprogram.state.code_index import get_pooled_repo_index

    act = str(cg_action or "search_symbols").strip().lower()
    if act not in {
        "search_symbols",
        "hybrid_search",
        "semantic_search",
        "find_references",
        "call_graph",
        "impact_analysis",
        "refresh",
        "repo_map",
    }:
        raise ValueError(f"unsupported mesh code_graph action: {act!r}")

    proj, root_real = _resolve_local_project_root(store, project_id)
    target_root = _resolve_confined_path(root_real, path) if str(path or "").strip() else root_real
    if not target_root.is_dir():
        target_root = target_root.parent
    eff_limit = max(1, min(100, int(limit or 50)))
    eff_depth = max(1, min(5, int(depth or 2)))

    idx = get_pooled_repo_index(target_root, refresh=(act != "refresh"), max_files=500)
    ident = store.get_identity()
    actor = origin_node_id or ident.node_id

    result: dict[str, Any]
    if act == "refresh":
        result = {"action": act, **idx.refresh()}
    elif act == "repo_map":
        rendered = idx.render_repo_map(max_tokens=max(200, min(4000, eff_limit * 40)))
        result = {"action": act, "repo_map": _scrub_dlp(rendered)}
    elif act == "search_symbols":
        matches = _sanitize_code_graph_value(idx.search_symbols(query, kind=kind, limit=eff_limit))
        result = {"action": act, "query": query, "count": len(matches), "symbols": matches}
    elif act == "hybrid_search":
        matches = _sanitize_code_graph_value(idx.hybrid_search(query, kind=kind, limit=eff_limit))
        result = {"action": act, "query": query, "count": len(matches), "symbols": matches}
    elif act == "semantic_search":
        matches = _sanitize_code_graph_value(idx.semantic_search(query, kind=kind, limit=eff_limit))
        result = {"action": act, "query": query, "count": len(matches), "symbols": matches}
    elif act == "find_references":
        refs = _sanitize_code_graph_value(idx.find_references(query, limit=eff_limit))
        result = {"action": act, "symbol": query, "count": len(refs), "references": refs}
    elif act == "impact_analysis":
        raw_files = list(changed_files) if changed_files is not None else [s.strip() for s in str(query or "").split(",") if s.strip()]
        safe_rels: list[str] = []
        for rf in raw_files[:32]:
            conf = _resolve_confined_path(root_real, str(rf), allow_missing_leaf=True)
            safe_rels.append(conf.relative_to(root_real).as_posix())
        imp = _sanitize_code_graph_value(idx.impact_analysis(safe_rels, depth=eff_depth, max_impacted=eff_limit))
        result = {"action": act, **imp}
    else:
        cg = _sanitize_code_graph_value(idx.call_graph(query, depth=eff_depth))
        result = {"action": act, **cg}

    _audit_event(action="mesh.code_graph", actor_principal=f"peer/{actor}", resource=f"{proj['mesh_project_id']}:{act}")
    return {"ok": True, "node_id": ident.node_id, **result}


def execute_local_lsp_op(
    store: MeshStateStore,
    *,
    project_id: str,
    lsp_action: str,
    path: str,
    line: int = 1,
    column: int = 1,
    query: str = "",
    origin_node_id: str | None = None,
) -> dict[str, Any]:
    """Run project-confined warm LanguageServer query locally for a paired mesh peer."""
    from openprogram.host.lsp import ServerUnavailable, get_server

    act = str(lsp_action or "definition").strip().lower()
    if act not in {"definition", "references", "diagnostics", "hover", "symbols"}:
        raise ValueError(f"unsupported mesh lsp action: {act!r}")

    proj, root_real = _resolve_local_project_root(store, project_id)
    target = _resolve_confined_path(root_real, path)
    if not target.is_file() or target.is_symlink():
        raise FileNotFoundError(f"file not found: {path!r}")

    ident = store.get_identity()
    actor = origin_node_id or ident.node_id
    rel_file = target.relative_to(root_real).as_posix()

    try:
        server = get_server(str(target))
        uri = server.open_file(str(target))
    except ServerUnavailable as exc:
        return {"ok": True, "node_id": ident.node_id, "action": act, "unavailable": str(exc)}

    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    line_idx = max(0, int(line or 1) - 1)
    col_idx = max(0, int(column or 1) - 1)
    src_line = lines[line_idx] if line_idx < len(lines) else ""
    utf16_char = len(src_line[:col_idx].encode("utf-16-le")) // 2
    pos = {"line": line_idx, "character": utf16_char}

    def _convert_locs(raw_locs: Any) -> list[dict[str, Any]]:
        seq = [raw_locs] if isinstance(raw_locs, dict) else (list(raw_locs) if isinstance(raw_locs, list) else [])
        out: list[dict[str, Any]] = []
        for loc in seq[:50]:
            if not isinstance(loc, dict):
                continue
            l_uri = str(loc.get("uri") or loc.get("targetUri") or "")
            span = loc.get("range") or loc.get("targetSelectionRange") or loc.get("targetRange") or {}
            st = span.get("start") or {}
            ln0 = max(0, int(st.get("line", 0)))
            ch0 = max(0, int(st.get("character", 0)))
            rel_loc = _safe_mesh_lsp_rel(l_uri, root_real)
            out.append({
                "path": rel_loc,
                "line": ln0 + 1,
                "column": ch0 + 1,
            })
        return out

    payload: dict[str, Any] = {"ok": True, "node_id": ident.node_id, "action": act, "path": rel_file}
    if act == "definition":
        res = server.request("textDocument/definition", {"textDocument": {"uri": uri}, "position": pos})
        payload["locations"] = _convert_locs(res)
    elif act == "references":
        res = server.request(
            "textDocument/references",
            {"textDocument": {"uri": uri}, "position": pos, "context": {"includeDeclaration": True}},
        )
        payload["locations"] = _convert_locs(res)
    elif act == "diagnostics":
        diags = server.wait_for_diagnostics(uri)
        items: list[dict[str, Any]] = []
        for d in list(diags or [])[:50]:
            if not isinstance(d, dict):
                continue
            st = ((d.get("range") or {}).get("start") or {})
            items.append({
                "line": int(st.get("line", 0)) + 1,
                "column": int(st.get("character", 0)) + 1,
                "severity": int(d.get("severity") or 1),
                "source": str(d.get("source") or ""),
                "message": _scrub_dlp(" ".join(str(d.get("message") or "").split())),
            })
        payload["diagnostics"] = items
    elif act == "hover":
        res = server.hover(uri, pos)
        contents = res.get("contents") if isinstance(res, dict) else None
        txt = ""
        if isinstance(contents, str):
            txt = contents
        elif isinstance(contents, dict):
            txt = str(contents.get("value") or "")
        elif isinstance(contents, list):
            txt = "\n\n".join(str(c.get("value") if isinstance(c, dict) else c) for c in contents if c)
        payload["hover"] = _scrub_dlp(txt.strip()[:4096])
    else:
        q = str(query or "").strip()
        if q:
            raw = server.workspace_symbols(q)
            syms_out: list[dict[str, Any]] = []
            for s in list(raw or [])[:50]:
                if not isinstance(s, dict):
                    continue
                loc = s.get("location") or {}
                l_uri = str(loc.get("uri") or "")
                ln0 = int(((loc.get("range") or {}).get("start") or {}).get("line", 0))
                syms_out.append({
                    "name": _scrub_dlp(str(s.get("name") or "?"), allow_block=False),
                    "kind": int(s.get("kind") or 0),
                    "path": _safe_mesh_lsp_rel(l_uri, root_real),
                    "line": ln0 + 1,
                })
            payload["symbols"] = syms_out
        else:
            raw = server.document_symbols(uri)
            payload["document_symbols"] = _sanitize_lsp_document_symbols(raw, root_real)

    _audit_event(action="mesh.lsp_query", actor_principal=f"peer/{actor}", resource=f"{proj['mesh_project_id']}:{rel_file}")
    return payload


def execute_local_file_op(
    store: MeshStateStore,
    *,
    project_id: str,
    action: str,
    path: str = "",
    content: str | None = None,
    pattern: str | None = None,
    max_bytes: int = 262_144,
    options: dict[str, Any] | None = None,
    origin_node_id: str | None = None,
    fencing_token: int | None = None,
) -> dict[str, Any]:
    """Execute one project-confined filesystem, code-graph, or LSP operation locally with DLP & audit logging."""
    act = str(action or "").strip().lower()
    if act == "code-graph":
        opts = dict(options or {})
        return execute_local_code_graph_op(
            store,
            project_id=project_id,
            cg_action=str(opts.get("cg_action") or "search_symbols"),
            query=str(pattern or opts.get("query") or ""),
            path=path,
            kind=str(opts["kind"]) if opts.get("kind") is not None else None,
            depth=int(opts.get("depth") or 2),
            limit=int(opts.get("limit") or 50),
            changed_files=opts.get("changed_files") if isinstance(opts.get("changed_files"), list) else None,
            origin_node_id=origin_node_id,
        )
    if act == "lsp":
        opts = dict(options or {})
        return execute_local_lsp_op(
            store,
            project_id=project_id,
            lsp_action=str(opts.get("lsp_action") or "definition"),
            path=path,
            line=int(opts.get("line") or 1),
            column=int(opts.get("column") or 1),
            query=str(pattern or opts.get("query") or ""),
            origin_node_id=origin_node_id,
        )
    if act not in {"read", "write", "delete", "list", "stat", "grep", "diff"}:
        raise ValueError(f"unsupported mesh file action: {act!r}")
    proj, root_real = _resolve_local_project_root(store, project_id)
    ident = store.get_identity()
    actor = origin_node_id or ident.node_id

    if act == "diff":
        proc = run_with_deadline(
            ["git", *_GIT_HARDENING_FLAGS, "-C", str(root_real), "diff", "--no-ext-diff", "HEAD"],
            encoding="utf-8", errors="replace",
            text=True,
            env=_scrubbed_exec_env(),
            timeout=10.0,
        )
        diff_txt = _scrub_dlp((proc.stdout or "")[:262_144])
        _audit_event(action="mesh.file_diff", actor_principal=f"peer/{actor}", resource=proj["mesh_project_id"])
        return {"ok": True, "node_id": ident.node_id, "action": "diff", "diff": diff_txt}

    target = _resolve_confined_path(root_real, path, allow_missing_leaf=(act in {"write", "delete"}))
    if act in {"write", "delete"}:
        from openprogram.operations.mesh.continuity import get_mesh_continuity_hub

        raw_tok = fencing_token
        if raw_tok is None and isinstance(options, dict) and "fencing_token" in options:
            raw_tok = options.get("fencing_token")
        eff_token: int | None = None
        if raw_tok is not None:
            if isinstance(raw_tok, bool) or not isinstance(raw_tok, int) or raw_tok < 1:
                raise ValueError("fencing_token must be a positive integer")
            eff_token = int(raw_tok)
        try:
            rel_scope = str(target.relative_to(root_real)).replace("\\", "/") or "*"
        except ValueError:
            rel_scope = str(path or "*").strip() or "*"
        # Write leases are keyed by the project's own id; the mesh id is
        # ``node:project``, which no lease can carry.
        allowed_write, conflict = get_mesh_continuity_hub().check_resource_write_allowed(
            proj["project_id"],
            rel_scope,
            actor,
            fencing_token=eff_token,
        )
        if not allowed_write:
            holder = conflict.holder_node_id if conflict is not None else "stale_fencing_token"
            raise PermissionError(f"resource write lease conflict ({holder})")
        expected = (options or {}).get("expected")

    if act == "stat":
        exists = target.exists()
        st = target.stat() if exists else None
        return {
            "ok": True,
            "node_id": ident.node_id,
            "action": "stat",
            "path": str(path or "."),
            "exists": exists,
            "is_dir": target.is_dir() if exists else False,
            "is_file": target.is_file() if exists else False,
            "size": int(st.st_size) if st is not None else 0,
            "mtime": float(st.st_mtime) if st is not None else 0.0,
        }

    if act == "list":
        if not target.is_dir():
            raise FileNotFoundError(f"directory not found: {path!r}")
        opts = dict(options or {})
        if opts.get("find"):
            files = _find_files(root_real, target, str(pattern or ""), include_ignored=bool(opts.get("include_ignored")))
            _audit_event(action="mesh.file_find", actor_principal=f"peer/{actor}", resource=f"{proj['mesh_project_id']}:{path}")
            return {"ok": True, "node_id": ident.node_id, "action": "list", "path": str(path or "."), "files": files}
        entries: list[dict[str, Any]] = []
        for child in sorted(target.iterdir(), key=lambda p: p.name):
            if child.name == ".git" or is_directory_link(child):
                continue
            try:
                st = child.stat()
                entries.append({
                    "name": child.name,
                    "is_dir": child.is_dir(),
                    "size": int(st.st_size) if child.is_file() else 0,
                })
            except OSError:
                continue
            if len(entries) >= _MAX_LIST_ENTRIES:
                break
        _audit_event(action="mesh.file_list", actor_principal=f"peer/{actor}", resource=f"{proj['mesh_project_id']}:{path}")
        return {"ok": True, "node_id": ident.node_id, "action": "list", "path": str(path or "."), "entries": entries}

    if act == "read":
        if not target.is_file():
            raise FileNotFoundError(f"file not found: {path!r}")
        cap = max(1, min(_MAX_READ_BYTES, int(max_bytes)))
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(target, flags)
        try:
            raw_bytes = os.read(fd, cap + 1)
        finally:
            os.close(fd)
        truncated = len(raw_bytes) > cap
        text, encoding = _text_to_send(raw_bytes[:cap])
        _audit_event(action="mesh.file_read", actor_principal=f"peer/{actor}", resource=f"{proj['mesh_project_id']}:{path}")
        return {
            "ok": True,
            "node_id": ident.node_id,
            "action": "read",
            "path": str(path),
            "content": _scrub_dlp(text),
            # Of the text before it is masked, so the reader can tell that something is missing.
            "bytes": len(raw_bytes[:cap] if encoding == UNKNOWN else text.encode("utf-8")),
            "encoding": encoding,
            "truncated": truncated,
        }

    if act == "write":
        if content is None:
            raise ValueError("content is required for file write")
        safe_text = _scrub_dlp(str(content))
        size = len(safe_text.encode("utf-8"))
        if size > _MAX_WRITE_BYTES:
            raise ValueError(f"write content exceeds {_MAX_WRITE_BYTES} bytes limit")
        _write_text(target, path, safe_text, expected)
        _audit_event(action="mesh.file_write", actor_principal=f"peer/{actor}", resource=f"{proj['mesh_project_id']}:{path}")
        return {"ok": True, "node_id": ident.node_id, "action": "write", "path": str(path), "bytes": size}

    if act == "delete":
        existed = False
        if target.exists():
            if target.is_symlink() or target.is_dir():
                raise ValueError(f"refusing to delete non-regular path: {path!r}")
            if expected is not None:
                _check_expected(path, target.read_bytes(), None, expected)
            target.unlink()
            existed = True
        _audit_event(action="mesh.file_delete", actor_principal=f"peer/{actor}", resource=f"{proj['mesh_project_id']}:{path}")
        return {"ok": True, "node_id": ident.node_id, "action": "delete", "path": str(path), "deleted": existed}

    # act == "grep"
    opts = dict(options or {})
    pat_raw = str(pattern or "").strip()
    if not pat_raw:
        raise ValueError("pattern is required for grep")
    fixed_strings = bool(opts.get("fixed_strings", False))
    case_insensitive = bool(opts.get("case_insensitive", False))
    if not fixed_strings:
        if len(pat_raw) > _MAX_GREP_PATTERN_LEN or _NESTED_QUANTIFIER_RE.search(pat_raw):
            raise ValueError("grep pattern too long or unsafe nested quantifier")
        try:
            rx = re.compile(pat_raw, re.IGNORECASE if case_insensitive else 0)
        except re.error as exc:
            raise ValueError(f"invalid grep regex: {exc}") from exc
    else:
        rx = re.compile(re.escape(pat_raw), re.IGNORECASE if case_insensitive else 0)

    glob_filter, include_ignored = str(opts.get("glob_filter") or ""), bool(opts.get("include_ignored"))
    file_type = str(opts.get("file_type") or "").strip().lstrip(".")
    if not _SAFE_GREP_FILETYPE_RE.fullmatch(file_type):
        file_type = ""
    context_lines = min(10, int(opts.get("context_lines") or 0))
    # Text outside ASCII in another encoding is invalid UTF-8 for ripgrep, so those files are searched here.
    legacy = [] if pat_raw.isascii() else _not_utf_8(target, glob_filter, file_type, include_ignored)
    in_small_file = target.is_file() and target.stat().st_size <= _MAX_GREP_FILE_BYTES
    searched = None if in_small_file and not pat_raw.isascii() else _grep_with_rg(
        root_real,
        target,
        pat_raw,
        without=frozenset(legacy),
        fixed_strings=fixed_strings,
        case_insensitive=case_insensitive,
        glob_filter=glob_filter,
        file_type=file_type,
        context_lines=context_lines,
        head_limit=int(opts["max_matches"]) if opts.get("max_matches") is not None else (int(opts["head_limit"]) if opts.get("head_limit") is not None else None),
        offset=int(opts.get("offset") or 0),
        include_ignored=include_ignored,
    )
    if searched is not None and legacy:
        searched = (searched[0] + _grep_with_walk(
            root_real, target, rx, glob_filter=glob_filter, file_type=file_type, context_lines=context_lines,
            include_ignored=include_ignored, only=legacy)[0], searched[1])
    matches, incomplete = searched or _grep_with_walk(
        root_real, target, rx, glob_filter=glob_filter, file_type=file_type, context_lines=context_lines,
        include_ignored=include_ignored)
    _audit_event(action="mesh.file_grep", actor_principal=f"peer/{actor}", resource=f"{proj['mesh_project_id']}:{path}")
    return {"ok": True, "node_id": ident.node_id, "action": "grep", **({"engine": "rg"} if searched else {}),
            "matches": matches, **({"incomplete": incomplete} if incomplete else {})}


async def _read_stream_capped(stream: asyncio.StreamReader | None, cap: int) -> bytes:
    if stream is None:
        return b""
    buf = bytearray()
    while True:
        chunk = await stream.read(8192)
        if not chunk:
            break
        if len(buf) < cap:
            room = cap - len(buf)
            buf.extend(chunk[:room])
    return bytes(buf)


#: In every command ``MeshExecutionBackend.run_bytes`` sends.
_BYTE_TRANSFER_MARKER = "__OP_BYTES_B64__:"
_LONG_BASE64 = re.compile(r"[A-Za-z0-9+/]{400,}={0,2}")
#: The working folder as ``MeshExecutionBackend.run`` and ``host.backend.workdir`` write it before a command.
_LEADING_CD = re.compile(r"cd (?:-- )?((?:'[^']*'|\"'\"|[^\s'\"])+)(?: && | \|\| exit\n)")
_NO_GIT_BASH = ("This Windows computer has no Git Bash. Install Git for Windows on it, or name its bash.exe in the "
                "setting shell.windows_bash_path.")
#: PowerShell's error for text it cannot parse, a command it does not have or
#: a parameter the command does not take, without the blanks it wraps lines at.
_NOT_POWERSHELL = re.compile(
    r"ParserError|CommandNotFoundException|isnotrecognizedasa|NamedParameterNotFound|Aparametercannotbefound")


def _sent_arguments(text: str) -> list[str] | None:
    """The argument list ``unified_exec`` wrote as ``exec ARGUMENTS``, or None for other shell text."""
    if not text.startswith("exec "):
        return None
    try:
        arguments = shlex.split(text[5:])
    except ValueError:
        return None
    return arguments if arguments and shlex.join(arguments) == text[5:] else None


#: The interpreter ``ptc.runner`` names for a peer, up to its program, and the one ``execute_code`` names.
_SENT_PYTHON = (["python3", "-I", "-B", "-X", "utf8", "-c"], ["python3", "-X", "utf8", "-c"])


def _sent_python(command: list[str], root: Path) -> tuple[list[str], str, Path] | None:
    """``(options, source, folder)`` of a program sent as ``python3 ... -c SOURCE``, or None for another command.

    A Windows computer has no ``python3``, only OpenProgram's own interpreter.
    """
    if sys.platform != "win32" or len(command) != 3 or command[:2] != ["/bin/sh", "-lc"]:
        return None
    text = command[2]
    if leading := _LEADING_CD.match(text):
        root = root / drive_path(shlex.split(leading.group(1))[0])
        text = text[leading.end():]
    for sent in _SENT_PYTHON:
        if not text.startswith(shlex.join(sent) + " "):
            continue
        try:
            arguments = shlex.split(text)
        except ValueError:
            return None
        if len(arguments) == len(sent) + 1 and shlex.join(arguments) == text:
            return sent[1:-1], arguments[-1], root
    return None


def _windows_program(command: list[str], folder: Path) -> list[str]:
    """The argv that starts a program in ``folder`` without a shell.

    ``CreateProcess`` starts no batch file (npm, for one) by its name and
    reads a relative program path against this process's own folder.
    """
    from openprogram.host._platform.terminal import executable_cmd

    program = os.path.join(folder, command[0]) if os.path.dirname(command[0]) else command[0]
    try:
        return executable_cmd([program, *command[1:]])
    except ValueError as exc:
        raise OSError(str(exc)) from exc


def _local_argv(command: list[str], env: dict[str, str], root: Path) -> tuple[list[str], dict[str, str], Path]:
    """``(argv, env, folder)`` that run a peer's command in ``root`` on this computer.

    Shell text travels as ``/bin/sh -lc TEXT`` whatever computer it is for.
    Windows has no such file, so there the text runs in the shell every local
    command uses (``command_shell.host_shell``): Git Bash, or PowerShell on a
    computer without it. For PowerShell the leading ``cd`` a sender adds for
    the working folder is translated, and an argument list sent with one
    starts without a shell. Other POSIX syntax stays as it is; ``OSError``
    refuses the byte transfer, which is nothing else.
    """
    if sys.platform != "win32":
        if len(command) == 3 and command[:2] == ["/bin/sh", "-lc"]:
            from openprogram.host.sandbox.recoverable_delete import SHIMS_ENV

            if not env.get(SHIMS_ENV):
                return command, env, root
            # A login shell sets PATH again, with the system's rm in front.
            command = [*command[:2], f'PATH="${SHIMS_ENV}:$PATH"; export PATH\n{command[2]}']
        return command, env, root
    if len(command) != 3 or command[:2] != ["/bin/sh", "-lc"]:
        return _windows_program(command, root), env, root
    from openprogram.host._platform import command_shell
    from openprogram.host.backend.local import host_shell_invocation

    text = command[2]
    profile = command_shell.host_shell()
    if profile.is_powershell:
        if _BYTE_TRANSFER_MARKER in text:
            raise OSError(f"the file tools and the folder list of a remote machine need a POSIX shell. {_NO_GIT_BASH}")
        leading = _LEADING_CD.match(text)
        if leading:
            folder = drive_path(shlex.split(leading.group(1))[0])
            text = text[leading.end():]
            arguments = _sent_arguments(text)
            if arguments:
                return _windows_program(arguments, root / folder), env, root / folder
            text = f"Set-Location -LiteralPath {command_shell.powershell_quoted(folder)} -ErrorAction Stop; {text}"
    args, _shell, child_env = host_shell_invocation(
        text, command_shell.environment_without_terminal(env), profile=profile)
    return list(args), dict(child_env or env), root


def _powershell_note(command: list[str], stderr: str) -> str:
    """What to tell the sender when PowerShell could not read the shell text it sent."""
    if sys.platform != "win32" or command[:2] != ["/bin/sh", "-lc"]:
        return ""
    from openprogram.host._platform import command_shell

    if not command_shell.host_shell().is_powershell or not _NOT_POWERSHELL.search(re.sub(r"\s+", "", stderr)):
        return ""
    return f"[Commands on this computer run in PowerShell, not in a POSIX shell. {_NO_GIT_BASH}]\n"


def _kill_proc_group(proc: asyncio.subprocess.Process) -> None:
    try:
        if os.name == "posix" and proc.pid:
            os.killpg(proc.pid, signal.SIGKILL)
            return
    except OSError:
        pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


def _env_with_trash(env: dict[str, str], trash: Any, sender: str) -> dict[str, str]:
    """``env`` for the command of a sender's agent: what it deletes moves into this computer's trash.

    ``trash`` names the run as ``MeshExecutionBackend.run`` sends it; None, for
    a command no agent gave, leaves ``env`` as it is.
    """
    if not isinstance(trash, dict) or not trash.get("owner") or not trash.get("run"):
        return env
    sent = trash.get("origin") if isinstance(trash.get("origin"), dict) else {}
    origin = {key: str(sent[key])[:200] for key in ("kind", "session_id", "run_id", "job_id", "task_id", "title")
              if sent.get(key)}
    from openprogram.host.sandbox.recoverable_delete import bind_trash_scope, prepare_child_env

    with bind_trash_scope(f"mesh-{trash['owner']}", str(trash["run"]), **origin, node_id=sender):
        return prepare_child_env(env) or env


async def execute_local_command(
    store: MeshStateStore,
    *,
    project_id: str,
    command: list[str],
    timeout_s: float = 30.0,
    session_id: str | None = None,
    origin_node_id: str | None = None,
    capability_lease: dict[str, Any] | None = None,
    coord: MeshCoordinator | None = None,
    extra_env: dict[str, str] | None = None,
    trash: Any = None,
) -> dict[str, Any]:
    """Execute one scrubbed, audited, durable command inside a local registered project."""
    if not isinstance(command, list) or not command or len(command) > 64:
        raise ValueError("command must be a non-empty list of 1..64 strings")
    clean_cmd = [str(part) for part in command if isinstance(part, str)]
    if len(clean_cmd) != len(command) or not clean_cmd[0].strip():
        raise ValueError("invalid command elements")
    eff_timeout = max(1.0, min(120.0, float(timeout_s)))

    proj, root_real = await asyncio.to_thread(_resolve_local_project_root, store, project_id)
    ident = await asyncio.to_thread(store.get_identity)
    actor_nid = origin_node_id or ident.node_id
    audit_hash = hashlib.sha256(
        json.dumps([actor_nid, ident.node_id, proj["mesh_project_id"], clean_cmd], separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    # The bytes of a file are no part of the record, on the way here or back.
    transfer = any(_BYTE_TRANSFER_MARKER in part for part in clean_cmd)
    job = await asyncio.to_thread(
        store.record_exec_job,
        origin_node_id=actor_nid,
        target_node_id=ident.node_id,
        project_id=proj["project_id"],
        command=[_LONG_BASE64.sub(lambda data: f"[{len(data[0])} characters]", part) for part in clean_cmd]
        if transfer else clean_cmd,
        audit_hash=audit_hash,
        session_id=session_id,
    )

    clean_env = _scrubbed_exec_env()
    if extra_env:
        from openprogram.operations.mesh.capability_proxy import (
            _BLOCKED_CALLER_ENV_NAMES,
            _SAFE_ENV_NAME_RE,
        )

        for ek, ev in extra_env.items():
            if _SAFE_ENV_NAME_RE.match(str(ek)) and str(ek) not in _BLOCKED_CALLER_ENV_NAMES:
                clean_env[str(ek)] = str(ev)

    cap_proxy = None
    if isinstance(capability_lease, dict) and coord is not None and capability_lease.get("lease_id"):
        from openprogram.operations.mesh.capability_proxy import RemoteCapabilityLoopbackProxy

        cap_proxy = RemoteCapabilityLoopbackProxy(
            coord,
            origin_node_id=actor_nid,
            lease=capability_lease,
        )
        await cap_proxy.start()
        clean_env.update(cap_proxy.placeholder_env)
        clean_env["OPENPROGRAM_CAPABILITY_PROXY_URL"] = cap_proxy.proxy_url
        clean_env["HTTP_PROXY"] = cap_proxy.proxy_url
        clean_env["http_proxy"] = cap_proxy.proxy_url

    out_b = b""
    err_b = b""
    status = "completed"
    exit_code: int | None = None
    # On Windows a job holds everything the command starts, also what
    # outlives its parent, as the new session does on POSIX.
    tree = ProcessTreeOwner() if sys.platform == "win32" else None
    try:
        try:
            clean_env = await asyncio.to_thread(_env_with_trash, clean_env, trash, actor_nid)
            source = None
            if sent := _sent_python(clean_cmd, root_real):
                # Through stdin: a Windows command line holds 32,767 characters.
                python_options, source, folder = sent
                argv = [sys.executable, *python_options, "-"]
            else:
                argv, clean_env, folder = _local_argv(clean_cmd, clean_env, root_real)
            options: dict[str, Any] = {
                "cwd": str(folder),
                "env": clean_env,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
            }
            if tree is not None:
                options["stdin"] = asyncio.subprocess.DEVNULL if source is None else asyncio.subprocess.PIPE
                proc = await tree.create_subprocess_exec(*argv, **options)
                if source is not None:
                    proc.stdin.write(source.encode("utf-8"))
                    proc.stdin.close()
            else:
                proc = await asyncio.create_subprocess_exec(
                    *argv, start_new_session=(os.name == "posix"), **options)
        except OSError as exc:
            err_msg = _scrub_dlp(f"{type(exc).__name__}: {exc}", allow_block=False)
            updated = await asyncio.to_thread(
                store.update_exec_job,
                job["job_id"],
                status="failed",
                exit_code=-1,
                stdout="",
                stderr=err_msg,
            )
            return updated or job

        try:
            out_task = asyncio.create_task(_read_stream_capped(proc.stdout, _MAX_EXEC_OUTPUT_BYTES))
            err_task = asyncio.create_task(_read_stream_capped(proc.stderr, _MAX_EXEC_OUTPUT_BYTES))
            await asyncio.wait_for(proc.wait(), timeout=eff_timeout)
            out_b = await out_task
            err_b = await err_task
            if tree is not None:
                tree.release()
            exit_code = int(proc.returncode if proc.returncode is not None else 0)
            if exit_code != 0:
                status = "failed"
        except asyncio.TimeoutError:
            status = "timed_out"
            if tree is not None:
                tree.terminate()
            else:
                _kill_proc_group(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                _log.debug("wait after killpg failed", exc_info=True)
            for t in (out_task, err_task):
                t.cancel()
            err_b = b"command timed out"
    finally:
        if tree is not None:
            tree.terminate()  # nothing is left to end once it was released
        if cap_proxy is not None:
            await cap_proxy.close()

    stdout_txt = _scrub_dlp(out_b[:_MAX_EXEC_OUTPUT_BYTES].decode("utf-8", errors="replace"), allow_block=False)
    stderr_txt = _scrub_dlp(err_b[:_MAX_EXEC_OUTPUT_BYTES].decode("utf-8", errors="replace"), allow_block=False)
    stderr_txt = _powershell_note(clean_cmd, stderr_txt) + stderr_txt
    updated = await asyncio.to_thread(
        store.update_exec_job,
        job["job_id"],
        status=status,
        exit_code=exit_code,
        stdout="" if transfer else stdout_txt,
        stderr=stderr_txt,
    )
    if transfer:
        updated = {**(updated or job), "stdout": stdout_txt}
    await asyncio.to_thread(
        _audit_event,
        action="mesh.remote_exec",
        outcome="success" if status == "completed" else status,
        actor_principal=f"peer/{actor_nid}",
        resource=f"{proj['mesh_project_id']}:{clean_cmd[0]}",
        metadata={"job_id": job["job_id"], "exit_code": exit_code, "audit_hash": audit_hash},
    )
    return updated or job


async def dispatch_node_file_op(
    coord: MeshCoordinator,
    *,
    node_id: str,
    action: str,
    project_id: str,
    path: str = "",
    content: str | None = None,
    pattern: str | None = None,
    max_bytes: int = 262_144,
    options: dict[str, Any] | None = None,
    visited_path: tuple[str, ...] = (),
    origin_node_id: str | None = None,
) -> dict[str, Any]:
    """Run or relay a remote project-confined filesystem, code-graph, or LSP operation across N nodes."""
    st = coord.store()
    ident = await asyncio.to_thread(st.get_identity)
    if ident.node_id in visited_path or len(visited_path) >= _MAX_HOPS:
        raise MeshCoordinatorError("forwarding loop detected in X-OpenProgram-Mesh-Path")
    target_nid = str(node_id or "").strip() or ident.node_id
    if target_nid == ident.node_id:
        return await asyncio.to_thread(
            execute_local_file_op,
            st,
            project_id=project_id,
            action=action,
            path=path,
            content=content,
            pattern=pattern,
            max_bytes=max_bytes,
            options=options,
            origin_node_id=origin_node_id or ident.node_id,
        )
    peer = await asyncio.to_thread(st.get_peer, target_nid)
    if peer is None:
        raise MeshCoordinatorError(f"unknown target node {target_nid!r}")
    body: dict[str, Any] = {
        "project_id": project_id,
        "path": path,
        "max_bytes": max_bytes,
    }
    if content is not None:
        body["content"] = content
    if pattern is not None:
        body["pattern"] = pattern
    if isinstance(options, dict) and options:
        body["options"] = options
    res = await coord._post_to_peer_or_relay(
        peer,
        f"/api/mesh/nodes/{target_nid}/files/{action}",
        body,
        visited=visited_path,
    )
    if res is None:
        raise MeshCoordinatorError(f"target node {target_nid!r} unreachable or denied file op")
    return res


async def dispatch_node_exec(
    coord: MeshCoordinator,
    *,
    node_id: str,
    project_id: str,
    command: list[str],
    timeout_s: float = 30.0,
    session_id: str | None = None,
    visited_path: tuple[str, ...] = (),
    origin_node_id: str | None = None,
    capability_lease: dict[str, Any] | None = None,
    capability_credentials: list[dict[str, Any]] | None = None,
    trash: Any = None,
) -> dict[str, Any]:
    """Run or relay an audited command execution on any connected mesh computer."""
    st = coord.store()
    ident = await asyncio.to_thread(st.get_identity)
    if ident.node_id in visited_path or len(visited_path) >= _MAX_HOPS:
        raise MeshCoordinatorError("forwarding loop detected in X-OpenProgram-Mesh-Path")
    target_nid = str(node_id or "").strip() or ident.node_id
    if target_nid == ident.node_id:
        job = await execute_local_command(
            st,
            project_id=project_id,
            command=command,
            timeout_s=timeout_s,
            session_id=session_id,
            origin_node_id=origin_node_id or ident.node_id,
            capability_lease=capability_lease,
            coord=coord,
            trash=trash,
        )
        return {"job": job}
    peer = await asyncio.to_thread(st.get_peer, target_nid)
    if peer is None:
        raise MeshCoordinatorError(f"unknown target node {target_nid!r}")

    issued_lease: dict[str, Any] | None = None
    broker = None
    if capability_credentials:
        from openprogram.operations.mesh.capability_proxy import get_mesh_capability_broker

        broker = get_mesh_capability_broker()
        issued_lease = broker.issue_lease(
            target_nid,
            capability_credentials,
            ttl_s=max(30.0, float(timeout_s) + 30.0),
        )
    req_body: dict[str, Any] = {
        "project_id": project_id,
        "command": command,
        "timeout_s": timeout_s,
        "session_id": session_id,
    }
    if issued_lease is not None:
        req_body["capability_lease"] = issued_lease
    if trash:
        req_body["trash"] = trash
    try:
        res = await coord._post_to_peer_or_relay(
            peer,
            f"/api/mesh/nodes/{target_nid}/exec",
            req_body,
            visited=visited_path,
        )
    finally:
        if broker is not None and issued_lease is not None:
            broker.revoke_lease(str(issued_lease["lease_id"]))
    if res is None:
        raise MeshCoordinatorError(f"target node {target_nid!r} unreachable or denied remote_exec")
    return res


def _extract_git_patch(workdir: str | None) -> str | None:
    """The uncommitted changes of ``workdir``, or None without any or with more than ``_MAX_PATCH_BYTES``.

    Bytes that are no UTF-8 stand in the patch as ``surrogateescape`` decodes them.
    """
    if not workdir:
        return None
    root = Path(workdir)
    if not root.is_dir() or not (root / ".git").exists():
        return None
    # Bytes: text mode drops the carriage returns of a file with CRLF lines,
    # and the peer's git then finds no such lines.
    proc = run_with_deadline(
        ["git", *_GIT_HARDENING_FLAGS, "-C", str(root), "diff", "--no-ext-diff", "HEAD"],
        env=_scrubbed_exec_env(),
        timeout=10.0,
    )
    # git can apply the first files of a patch that is cut off, so a long one is not sent.
    if proc.returncode != 0 or not 0 < len(proc.stdout) <= _MAX_PATCH_BYTES:
        return None
    return _scrub_dlp(proc.stdout.decode("utf-8", errors="surrogateescape"))


def _patch_fields(patch: str | None) -> dict[str, str | None]:
    """A patch in a handoff's JSON: as text, or in base64 when a file it changes is no UTF-8."""
    try:
        (patch or "").encode("utf-8")
    except UnicodeEncodeError:
        return {"patch_base64": base64.b64encode(patch.encode("utf-8", "surrogateescape")).decode("ascii")}
    return {"patch_text": patch}


def _patch_of(payload: dict[str, Any]) -> str | None:
    """The patch :func:`_patch_fields` put into a handoff."""
    if encoded := payload.get("patch_base64"):
        return base64.b64decode(str(encoded), validate=True).decode("utf-8", errors="surrogateescape") or None
    return str(payload.get("patch_text") or "") or None


def _patch_excerpt(patch: str | None) -> str | None:
    """The start of a patch for the handoff's record, which holds only valid Unicode."""
    return patch[:4096].encode("utf-8", errors="replace").decode("utf-8") if patch else None


def _validate_safe_git_patch(patch_text: str) -> None:
    encoded = patch_text.encode("utf-8", errors="surrogateescape")
    if len(encoded) > _MAX_PATCH_BYTES:
        raise PermissionError(f"git patch exceeds {_MAX_PATCH_BYTES} byte limit")
    if "GIT binary patch" in patch_text:
        raise PermissionError("binary git patches are forbidden in session handoffs")
    for line in patch_text.splitlines():
        if line.startswith(("new file mode 120", "old mode 120", "new mode 120")):
            raise PermissionError("symlink git patches (mode 120000) are forbidden")
        if line.startswith(("--- ", "+++ ", "diff --git ")):
            tokens = line.split()
            for tok in tokens[1:]:
                if tok == "/dev/null" and tokens[0] != "diff":
                    continue  # In place of the name of a file that is added or deleted.
                cleaned = tok.removeprefix("a/").removeprefix("b/").strip("\"'")
                parts = [p.lower() for p in Path(cleaned).parts]
                if ".." in parts or ".git" in parts or cleaned.startswith("/"):
                    raise PermissionError(f"unsafe path in git patch header: {tok!r}")


def _patch_leaves_project(root_real: Path, patch_text: str, env: dict[str, str]) -> bool:
    """Whether a file the patch names lies beyond a link, or has a name Windows does not allow.

    git takes a Windows junction for a plain folder.
    """
    for direction in ((), ("-R",)):  # The reversed patch lists the old name of a renamed file.
        listed = run_with_deadline(
            ["git", *_GIT_HARDENING_FLAGS, "-C", str(root_real), "apply", "--numstat", "-z", *direction, "-"],
            input=patch_text.encode("utf-8", errors="surrogateescape"), env=env, timeout=10.0,
        )
        for entry in filter(None, listed.stdout.decode("utf-8", errors="surrogateescape").split("\0")):
            try:
                _resolve_confined_path(root_real, entry.split("\t", 2)[-1], allow_missing_leaf=True)
            except OSError:
                return True
    return False


def _apply_git_patch(workdir: str | None, patch_text: str | None) -> bool:
    if not workdir or not patch_text:
        return False
    _validate_safe_git_patch(patch_text)
    root = Path(workdir)
    if not root.is_dir() or not (root / ".git").exists():
        return False
    safe_env = _scrubbed_exec_env()

    def applies(patch: str, *options: str) -> bool:
        return run_with_deadline(
            ["git", *_GIT_HARDENING_FLAGS, "-C", str(root), "apply", *options, "-"],
            input=patch.encode("utf-8", errors="surrogateescape"),
            env=safe_env,
            timeout=10.0,
        ).returncode == 0

    if sys.platform == "win32" and _patch_leaves_project(root.resolve(), patch_text, safe_env):
        return False
    if applies(patch_text, "--check"):
        return applies(patch_text)
    # The peer's files can have LF lines where this computer's have CRLF.
    from openprogram.state.files.patch_line_endings import with_crlf_of_files

    adapted = with_crlf_of_files(patch_text, root)
    return adapted is not None and applies(adapted, "--check") and applies(adapted)


async def accept_session_handoff(
    coord: MeshCoordinator,
    *,
    session_id: str,
    from_node_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Receive session state, message history & optional git patch on the new owner node."""
    st = coord.store()
    ident = await asyncio.to_thread(st.get_identity)
    sid = str(session_id or "").strip()
    if not sid:
        raise MeshCoordinatorError("session_id is required")
    existing = await asyncio.to_thread(st.get_session, sid)
    if existing is not None and existing["owner_node_id"] == ident.node_id:
        return {"ok": True, "already_owner": True, "session": existing, "patch_applied": False}
    if existing is not None and existing["owner_node_id"] != from_node_id:
        raise PermissionError(f"session {sid!r} is owned by {existing['owner_node_id']!r}, not {from_node_id!r}")

    repo_fp = str(payload.get("repo_fingerprint") or "").strip() or None
    local_proj = await asyncio.to_thread(st.find_local_project_by_fingerprint, repo_fp) if repo_fp else None
    new_mpid = local_proj["mesh_project_id"] if local_proj else None

    patch_applied = False
    patch_text = _patch_of(payload)
    if bool(payload.get("apply_patch", False)) and patch_text and local_proj is not None:
        patch_applied = await asyncio.to_thread(_apply_git_patch, local_proj.get("workdir"), patch_text)

    raw_msgs = payload.get("messages") or ()
    if not isinstance(raw_msgs, (list, tuple)):
        raise ValueError("messages must be a list")
    for msg in list(raw_msgs)[:_MAX_HANDOFF_MESSAGES]:
        if not isinstance(msg, dict) or not msg.get("client_msg_id"):
            continue
        raw_lts = msg.get("lamport_ts")
        safe_lts = int(raw_lts) if isinstance(raw_lts, int) and not isinstance(raw_lts, bool) else None
        await asyncio.to_thread(
            st.record_message,
            str(msg["client_msg_id"]),
            session_id=sid,
            owner_node_id=ident.node_id,
            origin_node_id=str(msg.get("origin_node_id") or from_node_id),
            role=str(msg.get("role") or "user"),
            content=str(msg.get("content") or ""),
            status=str(msg.get("status") or "delivered"),
            reply_text=msg.get("reply_text"),
            lamport_ts=safe_lts,
            mesh_project_id=new_mpid,
        )

    sess_meta = payload.get("session") if isinstance(payload.get("session"), dict) else {}
    transferred = await asyncio.to_thread(
        st.transfer_session_owner,
        sid,
        ident.node_id,
        mesh_project_id=new_mpid,
        title=str(sess_meta.get("title") or "") or None,
        expected_prev_owner_node_id=from_node_id if existing is not None else None,
    )
    ss = coord.get_session_store()
    if ss is not None:
        from openprogram.operations.mesh.session_sync import hydrate_mesh_session_into_store

        await asyncio.to_thread(hydrate_mesh_session_into_store, sid, mesh_store=st, session_store=ss)
    handoff = await asyncio.to_thread(
        st.record_handoff,
        session_id=sid,
        from_node_id=from_node_id,
        to_node_id=ident.node_id,
        repo_fingerprint=repo_fp,
        patch_text=_patch_excerpt(patch_text),
        summary=f"Accepted handoff from {from_node_id} (patch_applied={patch_applied})",
    )
    await coord.broadcast_event_to_peers(
        {
            "type": "mesh.session_handed_off",
            "session_id": sid,
            "from_node_id": from_node_id,
            "to_node_id": ident.node_id,
            "mesh_project_id": new_mpid,
            "lamport_ts": handoff["lamport_ts"],
        },
        exclude_node_ids={from_node_id},
    )
    return {"ok": True, "session": transferred, "handoff": handoff, "patch_applied": patch_applied}


async def handoff_session(
    coord: MeshCoordinator,
    *,
    session_id: str,
    target_node_id: str,
    include_git_diff: bool = True,
    apply_patch: bool = False,
) -> dict[str, Any]:
    """Atomically transfer a session + git diff patch from the current owner computer to *target_node_id*."""
    st = coord.store()
    ident = await asyncio.to_thread(st.get_identity)
    sid = str(session_id or "").strip()
    target_nid = str(target_node_id or "").strip()
    if not sid or not target_nid:
        raise MeshCoordinatorError("session_id and target_node_id are required")
    if target_nid == ident.node_id:
        raise MeshCoordinatorError("target_node_id cannot be local node")

    sess = await asyncio.to_thread(st.get_session, sid)
    if sess is None:
        raise MeshCoordinatorError(f"unknown session {sid!r}")
    if sess["owner_node_id"] != ident.node_id:
        raise PermissionError(f"only session owner {sess['owner_node_id']!r} may initiate handoff")

    peer = await asyncio.to_thread(st.get_peer, target_nid)
    if peer is None:
        raise MeshCoordinatorError(f"unknown target peer {target_nid!r}")

    repo_fp: str | None = None
    workdir: str | None = None
    mpid = sess.get("mesh_project_id")
    if mpid:
        proj = await asyncio.to_thread(st.get_local_project, mpid)
        if proj is not None:
            repo_fp = proj.get("repo_fingerprint")
            workdir = proj.get("workdir")

    ss = coord.get_session_store()
    if ss is not None:
        from openprogram.operations.mesh.session_sync import export_session_to_mesh

        await asyncio.to_thread(export_session_to_mesh, sid, mesh_store=st, session_store=ss)

    patch_text = await asyncio.to_thread(_extract_git_patch, workdir) if include_git_diff else None
    msgs = await asyncio.to_thread(st.list_messages, sid, limit=500)
    res = await coord._post_to_peer_or_relay(
        peer,
        f"/api/mesh/sessions/{sid}/handoff/accept",
        {
            "from_node_id": ident.node_id,
            "session": sess,
            "messages": msgs,
            "repo_fingerprint": repo_fp,
            **_patch_fields(patch_text),
            "apply_patch": bool(apply_patch),
        },
        visited=(),
    )
    if res is None or not res.get("ok"):
        raise MeshCoordinatorError(f"handoff to {target_nid!r} failed or target unreachable")

    remote_mpid = res.get("session", {}).get("mesh_project_id") if isinstance(res.get("session"), dict) else None
    updated_sess = await asyncio.to_thread(
        st.transfer_session_owner,
        sid,
        target_nid,
        mesh_project_id=remote_mpid,
    )
    handoff = await asyncio.to_thread(
        st.record_handoff,
        session_id=sid,
        from_node_id=ident.node_id,
        to_node_id=target_nid,
        repo_fingerprint=repo_fp,
        patch_text=_patch_excerpt(patch_text),
        summary=f"Handed off {sid} to {target_nid}",
    )
    await coord.broadcast_event_to_peers(
        {
            "type": "mesh.session_handed_off",
            "session_id": sid,
            "from_node_id": ident.node_id,
            "to_node_id": target_nid,
            "mesh_project_id": remote_mpid,
            "lamport_ts": handoff["lamport_ts"],
        },
        exclude_node_ids={target_nid},
    )
    return {
        "ok": True,
        "session": updated_sess,
        "handoff": handoff,
        "patch_applied": bool(res.get("patch_applied", False)),
    }


def _validate_safe_git_ref(raw_ref: str) -> str:
    ref = str(raw_ref or "").strip()
    if (
        not ref
        or not _SAFE_GIT_REF_RE.fullmatch(ref)
        or ".." in ref
        or "@{" in ref
        or ref.startswith(("-", "/"))
        or ref.endswith(("/", ".lock", "."))
        or any(part in {".git", ""} for part in ref.split("/"))
    ):
        raise ValueError(f"unsafe git ref name: {raw_ref!r}")
    return ref


def export_local_git_bundle(
    store: MeshStateStore,
    *,
    project_id: str,
    base_ref: str = "",
    max_commits: int = 32,
    origin_node_id: str | None = None,
) -> dict[str, Any]:
    """Export recent commits of a project repository as an authenticated P2P git bundle."""
    if isinstance(max_commits, bool):
        raise ValueError("max_commits cannot be boolean")
    proj, root_real = _resolve_local_project_root(store, project_id)
    if not (root_real / ".git").exists():
        raise FileNotFoundError(f"project {project_id!r} is not a git repository")
    safe_env = _scrubbed_exec_env()
    head_p = run_with_deadline(
        ["git", *_GIT_HARDENING_FLAGS, "-C", str(root_real), "rev-parse", "HEAD"],
        encoding="utf-8", errors="replace",
        text=True,
        env=safe_env,
        timeout=10.0,
    )
    if head_p.returncode != 0 or not head_p.stdout.strip():
        raise RuntimeError(f"failed to resolve HEAD for project {project_id!r}")
    head_sha = head_p.stdout.strip()
    br_p = run_with_deadline(
        ["git", *_GIT_HARDENING_FLAGS, "-C", str(root_real), "symbolic-ref", "--quiet", "--short", "HEAD"],
        encoding="utf-8", errors="replace",
        text=True,
        env=safe_env,
        timeout=10.0,
    )
    branch_name = br_p.stdout.strip() if br_p.returncode == 0 and br_p.stdout.strip() else "HEAD"

    rev_args: list[str]
    clean_base = str(base_ref or "").strip()
    if clean_base:
        safe_base = _validate_safe_git_ref(clean_base)
        mb = run_with_deadline(
            ["git", *_GIT_HARDENING_FLAGS, "-C", str(root_real), "merge-base", safe_base, "HEAD"],
            encoding="utf-8", errors="replace",
            text=True,
            env=safe_env,
            timeout=10.0,
        )
        if mb.returncode == 0 and mb.stdout.strip():
            rev_args = [f"{mb.stdout.strip()}..HEAD", "HEAD"]
        else:
            rev_args = ["-n", str(max(1, min(64, int(max_commits or 32)))), "HEAD"]
    else:
        rev_args = ["-n", str(max(1, min(64, int(max_commits or 32)))), "HEAD"]

    ident = store.get_identity()
    actor = origin_node_id or ident.node_id
    fd, tmp_path_str = tempfile.mkstemp(prefix="openprogram_mesh_bundle_", suffix=".bundle")
    os.close(fd)
    tmp_path = Path(tmp_path_str)
    try:
        bun_p = run_with_deadline(
            ["git", *_GIT_HARDENING_FLAGS, "-C", str(root_real), "bundle", "create", str(tmp_path), *rev_args],
            encoding="utf-8", errors="replace",
            text=True,
            env=safe_env,
            timeout=25.0,
        )
        if bun_p.returncode != 0 or not tmp_path.is_file():
            err = _scrub_dlp((bun_p.stderr or "").strip()[:240], allow_block=False)
            raise RuntimeError(f"git bundle create failed: {err or 'empty bundle'}")
        bun_size = tmp_path.stat().st_size
        if bun_size > _MAX_GIT_BUNDLE_BYTES:
            raise ValueError(f"git bundle exceeds {_MAX_GIT_BUNDLE_BYTES} byte limit ({bun_size} bytes)")
        raw_bytes = tmp_path.read_bytes()
    finally:
        tmp_path.unlink(missing_ok=True)
    digest = hashlib.sha256(raw_bytes).hexdigest()
    _audit_event(
        action="mesh.git_bundle_export",
        actor_principal=f"peer/{actor}",
        resource=f"{proj['mesh_project_id']}:{branch_name}",
        metadata={"bytes": len(raw_bytes), "head_sha": head_sha},
    )
    return {
        "ok": True,
        "node_id": ident.node_id,
        "project_id": proj["mesh_project_id"],
        "head_sha": head_sha,
        "branch": branch_name,
        "bytes": len(raw_bytes),
        "sha256": digest,
        "bundle_b64": base64.b64encode(raw_bytes).decode("ascii"),
    }


def import_local_git_bundle(
    store: MeshStateStore,
    *,
    project_id: str,
    bundle_b64: str,
    target_branch: str = "",
    origin_node_id: str | None = None,
) -> dict[str, Any]:
    """Verify an incoming P2P git bundle and fetch it into ``refs/remotes/mesh-peer/<peer>/<branch>``."""
    proj, root_real = _resolve_local_project_root(store, project_id)
    if not (root_real / ".git").exists():
        raise FileNotFoundError(f"project {project_id!r} is not a git repository")
    raw_b64 = str(bundle_b64 or "").strip()
    if not raw_b64:
        raise ValueError("bundle_b64 is required")
    if len(raw_b64) > ((_MAX_GIT_BUNDLE_BYTES * 4) // 3) + 64:
        raise ValueError(f"bundle_b64 exceeds {_MAX_GIT_BUNDLE_BYTES} byte limit")
    try:
        raw_bytes = base64.b64decode(raw_b64.encode("ascii"), validate=True)
    except Exception as exc:
        raise ValueError("invalid base64 in bundle_b64") from exc
    if len(raw_bytes) > _MAX_GIT_BUNDLE_BYTES:
        raise ValueError(f"git bundle exceeds {_MAX_GIT_BUNDLE_BYTES} byte limit")
    if not raw_bytes.startswith((b"# v2 git bundle\n", b"# v3 git bundle\n")):
        raise ValueError("invalid git bundle header")

    ident = store.get_identity()
    actor = re.sub(r"[^A-Za-z0-9._-]", "_", str(origin_node_id or "peer"))[:64] or "peer"
    raw_br = str(target_branch or "head").strip() or "head"
    if raw_br == "HEAD":
        raw_br = "head"
    safe_branch = _validate_safe_git_ref(raw_br)
    remote_ref = f"refs/remotes/mesh-peer/{actor}/{safe_branch}"
    safe_env = _scrubbed_exec_env()

    fd, tmp_path_str = tempfile.mkstemp(prefix="openprogram_mesh_inbundle_", suffix=".bundle")
    os.close(fd)
    tmp_path = Path(tmp_path_str)
    try:
        tmp_path.write_bytes(raw_bytes)
        ver_p = run_with_deadline(
            ["git", *_GIT_HARDENING_FLAGS, "-C", str(root_real), "bundle", "verify", str(tmp_path)],
            encoding="utf-8", errors="replace",
            text=True,
            env=safe_env,
            timeout=20.0,
        )
        if ver_p.returncode != 0:
            err = _scrub_dlp((ver_p.stderr or "").strip()[:240], allow_block=False)
            raise ValueError(f"git bundle verify failed: {err or 'missing prerequisite commits'}")
        head_lst = run_with_deadline(
            ["git", *_GIT_HARDENING_FLAGS, "-C", str(root_real), "bundle", "list-heads", str(tmp_path)],
            encoding="utf-8", errors="replace",
            text=True,
            env=safe_env,
            timeout=10.0,
        )
        if head_lst.returncode != 0:
            err = _scrub_dlp((head_lst.stderr or "").strip()[:240], allow_block=False)
            raise ValueError(f"git bundle list-heads failed: {err or 'corrupt bundle'}")
        head_lines = [ln.strip().split(None, 1) for ln in (head_lst.stdout or "").splitlines() if ln.strip()]
        if not head_lines or len(head_lines[0]) < 2:
            raise ValueError("git bundle contains no refs")
        src_ref = _validate_safe_git_ref(head_lines[0][1]) if head_lines[0][1] != "HEAD" else "HEAD"
        imported_sha = head_lines[0][0]
        fetch_p = run_with_deadline(
            [
                "git",
                *_GIT_HARDENING_FLAGS,
                "-C",
                str(root_real),
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                str(tmp_path),
                f"+{src_ref}:{remote_ref}",
            ],
            encoding="utf-8", errors="replace",
            text=True,
            env=safe_env,
            timeout=25.0,
        )
        if fetch_p.returncode != 0:
            err = _scrub_dlp((fetch_p.stderr or "").strip()[:240], allow_block=False)
            raise RuntimeError(f"git bundle fetch failed: {err}")
    finally:
        tmp_path.unlink(missing_ok=True)

    _audit_event(
        action="mesh.git_bundle_import",
        actor_principal=f"peer/{actor}",
        resource=f"{proj['mesh_project_id']}:{remote_ref}",
        metadata={"bytes": len(raw_bytes), "head_sha": imported_sha},
    )
    return {
        "ok": True,
        "node_id": ident.node_id,
        "project_id": proj["mesh_project_id"],
        "imported_ref": remote_ref,
        "head_sha": imported_sha,
        "bytes": len(raw_bytes),
    }


__all__ = [
    "accept_session_handoff",
    "audit_denied_remote_op",
    "dispatch_node_exec",
    "dispatch_node_file_op",
    "execute_local_code_graph_op",
    "execute_local_command",
    "execute_local_file_op",
    "execute_local_lsp_op",
    "export_local_git_bundle",
    "handoff_session",
    "import_local_git_bundle",
]
