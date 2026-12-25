"""Async post-edit mechanical verifiers and pre-finish turn.stop gates."""
from __future__ import annotations

import ast
import asyncio
import concurrent.futures
import inspect
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Sequence

from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.host._platform.terminal import node_tool_cmd

_log = logging.getLogger(__name__)
_BUILTIN_MAX_BYTES = 2 * 1024 * 1024
_EDIT_TOOLS = frozenset({"edit", "write", "apply_patch"})
_MAX_ISSUES_PER_REPORT = 12


@dataclass(frozen=True)
class VerificationIssue:
    """Single diagnostic produced by a mechanical verifier."""

    file_path: str
    line: int | None
    severity: Literal["error", "warning"]
    checker: str
    message: str


@dataclass(frozen=True)
class VerificationReport:
    """Structured result from running one mechanical verifier."""

    passed: bool
    issues: tuple[VerificationIssue, ...] = ()
    elapsed_ms: float = 0.0
    checker: str = ""

    def format_attachment(self) -> str:
        if self.passed or not self.issues:
            return ""
        lines = [f'<mechanical-verification checker="{self.checker or "verifier"}">']
        for issue in self.issues[:_MAX_ISSUES_PER_REPORT]:
            loc = f"{issue.file_path}:{issue.line}" if issue.line is not None else issue.file_path
            lines.append(f"[{issue.severity}] {loc}: {issue.message}")
        if len(self.issues) > _MAX_ISSUES_PER_REPORT:
            lines.append(f"... (+{len(self.issues) - _MAX_ISSUES_PER_REPORT} more)")
        lines.append("</mechanical-verification>")
        return "\n".join(lines)


def _read_bounded_text(path: str) -> str | None:
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return None
    if not p.is_file() or st.st_size > _BUILTIN_MAX_BYTES:
        return None
    try:
        return p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def check_python_syntax(path: str) -> VerificationReport:
    started = time.monotonic()
    text = _read_bounded_text(path)
    if text is None:
        return VerificationReport(passed=True, checker="syntax", elapsed_ms=(time.monotonic() - started) * 1000)
    try:
        ast.parse(text, filename=path)
    except SyntaxError as exc:
        msg = exc.msg or "invalid syntax"
        issue = VerificationIssue(
            file_path=path,
            line=exc.lineno,
            severity="error",
            checker="python-ast",
            message=msg,
        )
        return VerificationReport(
            passed=False,
            issues=(issue,),
            elapsed_ms=(time.monotonic() - started) * 1000,
            checker="syntax",
        )
    return VerificationReport(passed=True, checker="syntax", elapsed_ms=(time.monotonic() - started) * 1000)


def check_json_syntax(path: str) -> VerificationReport:
    started = time.monotonic()
    text = _read_bounded_text(path)
    if text is None:
        return VerificationReport(passed=True, checker="syntax", elapsed_ms=(time.monotonic() - started) * 1000)
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        issue = VerificationIssue(
            file_path=path,
            line=exc.lineno,
            severity="error",
            checker="json",
            message=exc.msg,
        )
        return VerificationReport(
            passed=False,
            issues=(issue,),
            elapsed_ms=(time.monotonic() - started) * 1000,
            checker="syntax",
        )
    return VerificationReport(passed=True, checker="syntax", elapsed_ms=(time.monotonic() - started) * 1000)


def check_toml_syntax(path: str) -> VerificationReport:
    started = time.monotonic()
    text = _read_bounded_text(path)
    if text is None:
        return VerificationReport(passed=True, checker="syntax", elapsed_ms=(time.monotonic() - started) * 1000)
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        issue = VerificationIssue(
            file_path=path,
            line=None,
            severity="error",
            checker="toml",
            message=str(exc),
        )
        return VerificationReport(
            passed=False,
            issues=(issue,),
            elapsed_ms=(time.monotonic() - started) * 1000,
            checker="syntax",
        )
    return VerificationReport(passed=True, checker="syntax", elapsed_ms=(time.monotonic() - started) * 1000)


def _run_builtin_syntax(paths: list[str]) -> VerificationReport:
    started = time.monotonic()
    issues: list[VerificationIssue] = []
    for path in paths:
        ext = os.path.splitext(path)[1].lower()
        if ext == ".py":
            rep = check_python_syntax(path)
        elif ext == ".json":
            rep = check_json_syntax(path)
        elif ext == ".toml":
            rep = check_toml_syntax(path)
        else:
            continue
        issues.extend(rep.issues)
    return VerificationReport(
        passed=not issues,
        issues=tuple(issues),
        elapsed_ms=(time.monotonic() - started) * 1000,
        checker="syntax",
    )


def _resolve_local_path(raw: str) -> str:
    from openprogram.host._platform.filesystem import drive_path

    raw = drive_path(raw)
    if os.path.isabs(raw):
        return raw
    try:
        from openprogram.state.worktree.path_resolve import resolve_path

        resolved, _outside = resolve_path(raw)
        return resolved
    except Exception:
        return raw


def _is_mesh_uri(raw: str) -> bool:
    return isinstance(raw, str) and raw.strip().startswith("mesh://")


def _partition_local_and_mesh_paths(paths: Iterable[str]) -> tuple[list[str], list[str]]:
    local_candidates: list[str] = []
    mesh_uris: list[str] = []
    seen_mesh: set[str] = set()
    for raw in paths:
        if not raw:
            continue
        cleaned = str(raw).strip()
        if not cleaned:
            continue
        if _is_mesh_uri(cleaned):
            if cleaned not in seen_mesh:
                seen_mesh.add(cleaned)
                mesh_uris.append(cleaned)
        else:
            local_candidates.append(cleaned)
    return _existing_local_files(local_candidates), mesh_uris


def _check_text_syntax(path_label: str, text: str, *, checker_name: str = "syntax") -> VerificationReport:
    started = time.monotonic()
    ext = os.path.splitext(path_label)[1].lower()
    issue: VerificationIssue | None = None
    if ext == ".py":
        try:
            ast.parse(text, filename=path_label)
        except SyntaxError as exc:
            issue = VerificationIssue(
                file_path=path_label,
                line=exc.lineno,
                severity="error",
                checker="python-ast",
                message=exc.msg or "invalid syntax",
            )
    elif ext == ".json":
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            issue = VerificationIssue(
                file_path=path_label,
                line=exc.lineno,
                severity="error",
                checker="json",
                message=exc.msg,
            )
    elif ext == ".toml":
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            issue = VerificationIssue(
                file_path=path_label,
                line=None,
                severity="error",
                checker="toml",
                message=str(exc),
            )
    elapsed = (time.monotonic() - started) * 1000
    if issue is not None:
        return VerificationReport(passed=False, issues=(issue,), elapsed_ms=elapsed, checker=checker_name)
    return VerificationReport(passed=True, elapsed_ms=elapsed, checker=checker_name)


def verify_mesh_paths(
    mesh_uris: Iterable[str],
    *,
    max_bytes: int = 262_144,
    timeout_s: float = 5.0,
    reader: Callable[[str], str | None] | None = None,
    remote_diagnostics: bool = True,
) -> VerificationReport:
    """Verify edited remote ``mesh://`` files via syntax checks + remote peer LSP diagnostics."""
    from urllib.parse import quote

    started = time.monotonic()
    syntax_exts = frozenset({".py", ".json", ".toml"})
    lsp_exts = syntax_exts | frozenset({".ts", ".tsx", ".js", ".jsx", ".go", ".rs"})
    targets = [
        uri
        for uri in dict.fromkeys(str(u).strip() for u in mesh_uris if _is_mesh_uri(str(u)))
        if os.path.splitext(uri)[1].lower() in lsp_exts
    ][:16]
    if not targets:
        return VerificationReport(passed=True, checker="mesh-syntax", elapsed_ms=(time.monotonic() - started) * 1000)

    MeshExecutionBackend = None
    parse_mesh_uri = None
    if reader is None:
        from openprogram.host.backend.mesh import MeshExecutionBackend as _MeshBackend
        from openprogram.host.backend.mesh import parse_mesh_uri as _parse_mesh_uri

        MeshExecutionBackend = _MeshBackend
        parse_mesh_uri = _parse_mesh_uri

    issues: list[VerificationIssue] = []
    deadline = started + max(0.5, float(timeout_s))
    for uri in targets:
        rem = deadline - time.monotonic()
        if rem <= 0.1:
            break
        ext = os.path.splitext(uri)[1].lower()
        target = None
        backend = None
        try:
            if reader is not None:
                content = reader(uri) if ext in syntax_exts else None
            else:
                assert parse_mesh_uri is not None and MeshExecutionBackend is not None
                target = parse_mesh_uri(uri)
                if not target.rel_path:
                    continue
                backend = MeshExecutionBackend(
                    target.node_id,
                    target.project_id,
                    timeout_s=min(5.0, max(0.5, rem)),
                )
                content = backend.read_file(target.rel_path, max_bytes=max_bytes) if ext in syntax_exts else None
        except Exception:
            _log.debug("mesh remote read skipped for %s (fail-open)", uri, exc_info=True)
            continue
        if content is not None:
            rep = _check_text_syntax(uri, content, checker_name="mesh-syntax")
            issues.extend(rep.issues)
        if remote_diagnostics and backend is not None and target is not None and (deadline - time.monotonic()) > 0.35:
            try:
                st_code, data = backend._request_json(
                    "POST",
                    f"/api/mesh/nodes/{quote(target.node_id, safe='')}/files/lsp",
                    {
                        "project_id": target.project_id,
                        "path": target.rel_path,
                        "options": {"lsp_action": "diagnostics"},
                    },
                    timeout_s=min(2.5, max(0.3, deadline - time.monotonic())),
                )
                diags = data.get("diagnostics") if st_code == 200 and isinstance(data, dict) else None
                if isinstance(diags, list):
                    for d in diags[:8]:
                        if not isinstance(d, dict):
                            continue
                        sev = str(d.get("severity") or "").lower()
                        if sev in {"error", "1"} or d.get("severity") == 1:
                            msg = str(d.get("message") or "remote LSP error").strip()
                            line_no = d.get("line")
                            issues.append(
                                VerificationIssue(
                                    file_path=uri,
                                    line=int(line_no) if isinstance(line_no, int) else None,
                                    severity="error",
                                    checker="mesh-lsp",
                                    message=msg[:240],
                                )
                            )
            except Exception:
                _log.debug("mesh remote LSP diagnostics skipped for %s", uri, exc_info=True)
    return VerificationReport(
        passed=not issues,
        issues=tuple(issues[:_MAX_ISSUES_PER_REPORT]),
        elapsed_ms=(time.monotonic() - started) * 1000,
        checker="mesh-lsp" if any(i.checker == "mesh-lsp" for i in issues) else "mesh-syntax",
    )


def _existing_local_files(paths: Iterable[str]) -> list[str]:
    out: list[str] = []
    for p in paths:
        if not p:
            continue
        candidate = _resolve_local_path(str(p))
        if os.path.isfile(candidate):
            out.append(candidate)
    return list(dict.fromkeys(out))


@dataclass(frozen=True)
class _VerifierEntry:
    priority: int
    seq: int
    name: str
    extensions: frozenset[str] | None
    timeout_s: float
    fn: Callable[[list[str]], Any]


class PostEditVerifierRegistry:
    """Thread-safe priority registry of async/sync post-edit mechanical verifiers."""

    def __init__(self, *, register_builtin: bool = False) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._entries: list[_VerifierEntry] = []
        if register_builtin:
            self.register(
                "syntax",
                _run_builtin_syntax,
                extensions={".py", ".json", ".toml"},
                timeout_s=2.0,
                priority=10,
            )
            self.register(
                "lsp",
                _run_builtin_warm_lsp,
                timeout_s=1.0,
                priority=20,
            )

    def register(
        self,
        name: str,
        fn: Callable[[list[str]], Any],
        *,
        extensions: Iterable[str] | None = None,
        timeout_s: float = 5.0,
        priority: int = 100,
    ) -> Callable[[], None]:
        exts = frozenset(e.lower() if e.startswith(".") else f".{e.lower()}" for e in extensions) if extensions else None
        with self._lock:
            seq = self._seq
            self._seq += 1
            entry = _VerifierEntry(
                priority=int(priority),
                seq=seq,
                name=str(name),
                extensions=exts,
                timeout_s=max(0.1, float(timeout_s)),
                fn=fn,
            )
            self._entries.append(entry)
            self._entries.sort(key=lambda e: (e.priority, e.seq))

        def unregister() -> None:
            with self._lock:
                self._entries = [e for e in self._entries if e.seq != seq]

        return unregister

    async def verify_paths(
        self,
        paths: Iterable[str],
        *,
        timeout_s: float = 3.0,
    ) -> list[VerificationReport]:
        unique_paths = await asyncio.to_thread(_existing_local_files, list(paths))
        if not unique_paths:
            return []
        with self._lock:
            entries = list(self._entries)
        reports: list[VerificationReport] = []
        for entry in entries:
            if entry.extensions is not None:
                matched = [p for p in unique_paths if os.path.splitext(p)[1].lower() in entry.extensions]
            else:
                matched = unique_paths
            if not matched:
                continue
            budget = min(max(0.1, float(timeout_s)), entry.timeout_s)
            try:
                if inspect.iscoroutinefunction(entry.fn):
                    res = await asyncio.wait_for(entry.fn(matched), timeout=budget)
                else:
                    res = await asyncio.wait_for(asyncio.to_thread(entry.fn, matched), timeout=budget)
            except asyncio.TimeoutError:
                _log.warning("post-edit verifier %r timed out after %.2fs (fail-open)", entry.name, budget)
                continue
            except Exception:
                _log.warning("post-edit verifier %r failed (fail-open)", entry.name, exc_info=True)
                continue
            if isinstance(res, VerificationReport):
                reports.append(res)
        return reports


class SessionDirtyFiles:
    """Thread-safe bounded LRU tracking locally edited files per session."""

    def __init__(self, *, max_sessions: int = 256) -> None:
        self._max_sessions = max(1, int(max_sessions))
        self._lock = threading.Lock()
        self._sessions: OrderedDict[str, list[str]] = OrderedDict()

    def mark_edited(self, session_id: str, paths: Iterable[str]) -> None:
        if not session_id:
            return
        clean = [str(p) for p in paths if p]
        if not clean:
            return
        with self._lock:
            existing = self._sessions.get(session_id, [])
            merged = list(dict.fromkeys([*existing, *clean]))
            self._sessions[session_id] = merged
            self._sessions.move_to_end(session_id)
            while len(self._sessions) > self._max_sessions:
                self._sessions.popitem(last=False)

    def get_dirty(self, session_id: str) -> list[str]:
        if not session_id:
            return []
        with self._lock:
            return list(self._sessions.get(session_id, ()))

    def clear(self, session_id: str) -> list[str]:
        if not session_id:
            return []
        with self._lock:
            return list(self._sessions.pop(session_id, ()))


_FILE_CHANGES: Callable[[str, Any], list[Any] | None] | None = None


def register_file_changes(reader: Callable[[str, Any], list[Any] | None] | None) -> None:
    """Register what a call does to each file, as its tool reads it, via ``lower_layers``."""
    global _FILE_CHANGES
    _FILE_CHANGES = reader


def extract_edited_paths(tool_name: str, arguments: Any, result: Any = None) -> list[str]:
    """Extract edited local or ``mesh://`` file paths for edit/write/apply_patch calls."""
    if tool_name not in _EDIT_TOOLS:
        return []
    if not isinstance(arguments, dict):
        return []
    paths: list[str] = []
    if tool_name in {"edit", "write"}:
        raw = arguments.get("file_path") or arguments.get("path")
        if isinstance(raw, str) and raw.strip():
            paths = [str(raw)]
    else:
        changes = _FILE_CHANGES(tool_name, arguments) if _FILE_CHANGES is not None else None
        paths = list(dict.fromkeys(
            change.moved_to or change.path
            for change in changes or ()
            if change.kind != "delete" and change.path
        ))
    details = getattr(result, "details", None)
    if isinstance(details, dict) and details.get("remote"):
        return [p for p in paths if _is_mesh_uri(p)]
    return paths


def format_verification_attachment(reports: Iterable[VerificationReport]) -> str:
    parts = [r.format_attachment() for r in reports if not r.passed]
    return "\n\n".join(part for part in parts if part)


def _current_session_id() -> str | None:
    try:
        from openprogram.state.store import _store

        shim = _store.get()
        sid = getattr(shim, "session_id", None) if shim is not None else None
        if sid:
            return str(sid)
    except Exception:
        _log.debug("store session lookup unavailable", exc_info=True)
    try:
        from openprogram.state.facts.execution import current_session_id

        sid = current_session_id()
        return str(sid) if sid else None
    except Exception:
        return None


async def run_post_edit_verifiers(
    tool_name: str,
    arguments: Any,
    result: Any = None,
    *,
    session_id: str | None = None,
    registry: PostEditVerifierRegistry | None = None,
    dirty_files: SessionDirtyFiles | None = None,
    timeout_s: float = 3.0,
) -> list[VerificationReport]:
    """Run registered mechanical verifiers on newly edited local and ``mesh://`` files."""
    if getattr(result, "is_error", False):
        return []
    raw_paths = extract_edited_paths(tool_name, arguments, result)
    if not raw_paths:
        return []
    local_paths, mesh_uris = await asyncio.to_thread(_partition_local_and_mesh_paths, raw_paths)
    if not local_paths and not mesh_uris:
        return []
    sid = session_id if session_id is not None else _current_session_id()
    if sid:
        (dirty_files or get_dirty_files()).mark_edited(sid, [*local_paths, *mesh_uris])
    reports: list[VerificationReport] = []
    if local_paths:
        reg = registry if registry is not None else get_verifier_registry()
        reports.extend(await reg.verify_paths(local_paths, timeout_s=timeout_s))
    if mesh_uris:
        reports.append(await asyncio.to_thread(verify_mesh_paths, mesh_uris, timeout_s=timeout_s))
    return reports


def _run_verifier_sync(verifier_fn: Callable[[list[str]], Any], paths: list[str]) -> Any:
    res = verifier_fn(paths)
    if inspect.isawaitable(res):
        async def _bounded():
            return await asyncio.wait_for(res, timeout=10.0)

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(_bounded())
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            return pool.submit(asyncio.run, _bounded()).result(timeout=10.5)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    return res


_SPECULATIVE_REPAIR_FACTORY: Callable[[list[str], str], Any] | None = None


def register_speculative_repair_factory(
    factory: Callable[[list[str], str], Any] | None,
) -> None:
    """Register the runtime speculative-repair executor factory via ``lower_layers``."""
    global _SPECULATIVE_REPAIR_FACTORY
    _SPECULATIVE_REPAIR_FACTORY = factory


def make_pre_finish_verification_gate(
    verifier_fn: Callable[[list[str]], Any],
    *,
    max_repairs: int = 2,
    dirty_files: SessionDirtyFiles | None = None,
    speculative_repair_on_failure: bool | None = None,
    speculative_executor_factory: Callable[[list[str], str], Any] | None = None,
) -> Callable[[Any], str | None]:
    """Build a ``turn.stop`` gate verifying dirty files before completing a turn."""
    attempts: dict[str, int] = {}
    last_reasons: dict[str, str] = {}
    lock = threading.Lock()
    store = dirty_files or get_dirty_files()
    spec_enabled = (
        (speculative_repair_on_failure is True)
        or (
            speculative_repair_on_failure is None
            and os.environ.get("OPENPROGRAM_SPECULATIVE_VERIFICATION_REPAIR", "").strip().lower()
            in {"1", "true", "yes", "on"}
        )
    )

    def _try_speculative_repair(session_id: str, paths: list[str], prior_reason: str) -> bool:
        if not spec_enabled:
            return False
        factory = speculative_executor_factory or _SPECULATIVE_REPAIR_FACTORY
        if factory is None:
            return False
        try:
            executor = factory(paths, prior_reason)
            if executor is None:
                return False

            async def _run_spec() -> bool:
                import uuid

                sbx_id = f"spec_gate_{uuid.uuid4().hex[:10]}"

                async def _inner() -> bool:
                    res = executor(
                        {
                            "session_id": session_id,
                            "sandbox_id": sbx_id,
                            "prompt": (
                                "Fix the failing verification diagnostics without altering unrelated behavior. "
                                "Reply with a unified git diff patch:\n"
                                + prior_reason[:4000]
                            ),
                            "depth": 0,
                        }
                    )
                    if inspect.isawaitable(res):
                        res = await res
                    if not getattr(res, "verifier_passed", False):
                        return False
                    if int(getattr(res, "taint_violations", 0) or 0) > 0:
                        return False
                    promoter = getattr(executor, "winner_promoter", None)
                    meta = getattr(res, "metadata", None)
                    diff_txt = str(meta.get("diff_text") or "") if isinstance(meta, dict) else ""
                    if callable(promoter) and diff_txt.strip():
                        promo = promoter(
                            {"config": {"base_sandbox_id": sbx_id}, "workspace_id": session_id or "default"},
                            {"verifier_report": {"metadata": {"diff_text": diff_txt}}, "taint_violations": 0},
                        )
                        if inspect.isawaitable(promo):
                            await promo
                    post = _run_verifier_sync(verifier_fn, paths)
                    if isinstance(post, str):
                        return not post.strip()
                    if isinstance(post, VerificationReport):
                        return post.passed
                    if isinstance(post, Iterable):
                        return not any(isinstance(r, VerificationReport) and not r.passed for r in post)
                    return True

                try:
                    return await asyncio.wait_for(_inner(), timeout=14.0)
                finally:
                    cleaner = getattr(executor, "cleanup_sandbox", None)
                    if callable(cleaner):
                        c_res = cleaner(sbx_id)
                        if inspect.isawaitable(c_res):
                            await c_res

            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="op-spec-gate")
            try:
                return bool(pool.submit(asyncio.run, _run_spec()).result(timeout=15.0))
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            _log.debug("speculative verification repair skipped for %s", session_id, exc_info=True)
            return False

    def _gate(event: Any) -> str | None:
        payload = getattr(event, "payload", None) or {}
        session_id = str(payload.get("session_id") or "")
        local_paths, mesh_uris = _partition_local_and_mesh_paths(store.get_dirty(session_id))
        paths = [*local_paths, *mesh_uris]
        if not paths:
            return None
        stop_active = bool(payload.get("stop_hook_active"))
        should_spec_repair = False
        prev_reason = ""
        with lock:
            if not stop_active:
                attempts[session_id] = 0
                last_reasons.pop(session_id, None)
            used = attempts.get(session_id, 0)
            prev_reason = last_reasons.get(session_id, "")
            if used >= max_repairs:
                attempts.pop(session_id, None)
                last_reasons.pop(session_id, None)
                should_spec_repair = bool(spec_enabled and prev_reason)
                if not should_spec_repair:
                    store.clear(session_id)
                    return None
        if should_spec_repair:
            _try_speculative_repair(session_id, paths, prev_reason)
            store.clear(session_id)
            return None
        try:
            verdict = _run_verifier_sync(verifier_fn, paths)
        except Exception:
            _log.warning("pre-finish verifier failed (fail-open)", exc_info=True)
            store.clear(session_id)
            with lock:
                attempts.pop(session_id, None)
                last_reasons.pop(session_id, None)
            return None

        reason = ""
        if isinstance(verdict, str):
            reason = verdict.strip()
        elif isinstance(verdict, VerificationReport):
            if not verdict.passed:
                reason = verdict.format_attachment() or "mechanical verification failed"
        elif isinstance(verdict, Iterable):
            reports = [r for r in verdict if isinstance(r, VerificationReport) and not r.passed]
            if reports:
                reason = format_verification_attachment(reports) or "mechanical verification failed"

        if not reason:
            store.clear(session_id)
            with lock:
                attempts.pop(session_id, None)
                last_reasons.pop(session_id, None)
            return None
        with lock:
            attempts[session_id] = attempts.get(session_id, 0) + 1
            last_reasons[session_id] = reason
            while len(attempts) > 512:
                evict_sid = next(iter(attempts))
                attempts.pop(evict_sid, None)
                last_reasons.pop(evict_sid, None)
        return reason

    return _gate


_DEFAULT_DIRTY_FILES = SessionDirtyFiles()


def get_dirty_files() -> SessionDirtyFiles:
    return _DEFAULT_DIRTY_FILES


def _run_checker(cmd: list[str], *, capture_output: bool = True, **options: Any) -> subprocess.CompletedProcess:
    """``subprocess.run`` for a checker, whose time limit ends every process it started."""
    del capture_output  # Always captured.
    return run_with_deadline(cmd, **options)


def ruff_check_verifier(
    paths: list[str],
    *,
    timeout_s: float = 10.0,
    runner: Callable[..., Any] | None = None,
) -> VerificationReport:
    """Run bounded ``ruff check`` over modified Python files."""
    started = time.monotonic()
    py_paths = [p for p in paths if str(p).endswith(".py") and Path(p).is_file()]
    if not py_paths:
        return VerificationReport(passed=True, checker="ruff", elapsed_ms=(time.monotonic() - started) * 1000)
    run_cmd = runner or _run_checker
    cmd = [sys.executable, "-m", "ruff", "check", "--output-format", "json", "--", *py_paths]
    try:
        proc = run_cmd(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.2, float(timeout_s)),
        )
    except FileNotFoundError:
        return VerificationReport(passed=True, checker="ruff", elapsed_ms=(time.monotonic() - started) * 1000)
    except Exception as exc:
        return VerificationReport(
            passed=False,
            issues=(VerificationIssue(
                file_path=py_paths[0],
                line=None,
                severity="error",
                checker="ruff",
                message=f"ruff execution failed: {type(exc).__name__}: {exc}",
            ),),
            elapsed_ms=(time.monotonic() - started) * 1000,
            checker="ruff",
        )
    if getattr(proc, "returncode", 0) == 0:
        return VerificationReport(passed=True, checker="ruff", elapsed_ms=(time.monotonic() - started) * 1000)
    raw_stderr = str(getattr(proc, "stderr", "") or "")
    raw_stdout = str(getattr(proc, "stdout", "") or "")
    if not raw_stdout.strip() and "no module named ruff" in raw_stderr.lower():
        return VerificationReport(passed=True, checker="ruff", elapsed_ms=(time.monotonic() - started) * 1000)
    issues: list[VerificationIssue] = []
    try:
        parsed = json.loads(getattr(proc, "stdout", "") or "[]")
        if isinstance(parsed, list):
            for entry in parsed[:_MAX_ISSUES_PER_REPORT]:
                if not isinstance(entry, dict):
                    continue
                loc = entry.get("location") if isinstance(entry.get("location"), dict) else {}
                issues.append(VerificationIssue(
                    file_path=str(entry.get("filename") or py_paths[0]),
                    line=loc.get("row"),
                    severity="error",
                    checker="ruff",
                    message=f"{entry.get('code', 'RUFF')}: {entry.get('message', '')}".strip(),
                ))
    except ValueError:
        pass
    if not issues:
        raw_err = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "ruff check failed").strip()
        issues.append(VerificationIssue(
            file_path=py_paths[0],
            line=None,
            severity="error",
            checker="ruff",
            message=raw_err[:300],
        ))
    return VerificationReport(
        passed=False,
        issues=tuple(issues),
        elapsed_ms=(time.monotonic() - started) * 1000,
        checker="ruff",
    )


def targeted_pytest_verifier(
    paths: list[str],
    *,
    test_paths: list[str] | None = None,
    timeout_s: float = 20.0,
    runner: Callable[..., Any] | None = None,
) -> VerificationReport:
    """Run bounded targeted pytest on explicitly provided or modified test files."""
    started = time.monotonic()
    candidates = list(test_paths or [p for p in paths if Path(p).name.startswith("test_") and p.endswith(".py")])
    existing = [p for p in candidates if Path(p).is_file()]
    if not existing:
        return VerificationReport(passed=True, checker="pytest", elapsed_ms=(time.monotonic() - started) * 1000)
    run_cmd = runner or _run_checker
    # UTF-8 mode, as the shell tool gives Python: the report is read as UTF-8.
    # No summary of warnings: it comes after the failures and would take their place in the end that is kept.
    cmd = [sys.executable, "-X", "utf8", "-m", "pytest", "-q", "--tb=short", "--disable-warnings", "--", *existing]
    try:
        proc = run_cmd(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.2, float(timeout_s)),
        )
    except Exception as exc:
        return VerificationReport(
            passed=False,
            issues=(VerificationIssue(
                file_path=existing[0],
                line=None,
                severity="error",
                checker="pytest",
                message=f"pytest execution failed: {exc}",
            ),),
            elapsed_ms=(time.monotonic() - started) * 1000,
            checker="pytest",
        )
    if getattr(proc, "returncode", 0) == 0:
        return VerificationReport(passed=True, checker="pytest", elapsed_ms=(time.monotonic() - started) * 1000)
    snippet = (getattr(proc, "stdout", "") or getattr(proc, "stderr", "") or "pytest failed").strip()
    return VerificationReport(
        passed=False,
        issues=(VerificationIssue(
            file_path=existing[0],
            line=None,
            severity="error",
            checker="pytest",
            message=snippet[-400:],
        ),),
        elapsed_ms=(time.monotonic() - started) * 1000,
        checker="pytest",
    )


def select_impacted_tests(
    repo_root: Path | str,
    changed_files: Sequence[str],
    *,
    depth: int = 3,
    workspace_id: str = "default",
    exclude_quarantined: bool = True,
    min_interval_s: float = 0.0,
) -> dict[str, Any]:
    """Select test files transitively impacted by ``changed_files``, skipping quarantined flaky tests."""
    from openprogram.state.code_index import get_pooled_repo_index
    from openprogram.state.test_quarantine import get_flaky_test_quarantine_store

    root_path = Path(repo_root).resolve()
    idx = get_pooled_repo_index(
        root_path,
        refresh=min_interval_s <= 0.0,
        min_interval_s=max(0.0, float(min_interval_s)),
    )
    if min_interval_s > 0.0:
        idx.refresh_if_stale(min_interval_s=float(min_interval_s))
    impact = idx.impact_analysis(changed_files, depth=depth)
    raw_tests = list(impact.get("impacted_test_files") or ())
    qstore = get_flaky_test_quarantine_store()
    selected: list[str] = []
    skipped_quarantined: list[str] = []
    for rel in raw_tests:
        if exclude_quarantined and qstore.is_quarantined(rel, workspace_id=workspace_id):
            skipped_quarantined.append(rel)
        else:
            selected.append(rel)
    return {
        **impact,
        "selected_tests": selected,
        "skipped_quarantined": skipped_quarantined,
    }


def selective_pytest_verifier(
    paths: list[str],
    *,
    repo_root: Path | str | None = None,
    workspace_id: str = "default",
    depth: int = 3,
    exclude_quarantined: bool = True,
    record_outcomes: bool = True,
    timeout_s: float = 30.0,
    runner: Callable[..., Any] | None = None,
) -> VerificationReport:
    """Run targeted pytest only for call-graph/import-impacted non-quarantined Python test files."""
    started = time.monotonic()
    root = Path(repo_root).resolve() if repo_root else Path(os.getcwd()).resolve()
    plan = select_impacted_tests(
        root,
        paths,
        depth=depth,
        workspace_id=workspace_id,
        exclude_quarantined=exclude_quarantined,
    )
    py_candidates = [
        (rel, str(root / rel))
        for rel in plan["selected_tests"]
        if rel.lower().endswith(".py") and (root / rel).is_file()
    ]
    if not py_candidates:
        return VerificationReport(passed=True, checker="selective_pytest", elapsed_ms=(time.monotonic() - started) * 1000)

    all_issues: list[VerificationIssue] = []
    overall_passed = True
    qstore = None
    if record_outcomes:
        from openprogram.state.test_quarantine import get_flaky_test_quarantine_store

        qstore = get_flaky_test_quarantine_store()

    for rel, abs_path in py_candidates:
        sub_rep = targeted_pytest_verifier(
            paths,
            test_paths=[abs_path],
            timeout_s=timeout_s,
            runner=runner,
        )
        if not sub_rep.passed:
            overall_passed = False
            all_issues.extend(sub_rep.issues)
        if qstore is not None:
            try:
                qstore.record_outcome(
                    rel,
                    passed=sub_rep.passed,
                    workspace_id=workspace_id,
                    duration_ms=sub_rep.elapsed_ms,
                )
            except Exception:
                _log.debug("failed recording test outcome for %s", rel, exc_info=True)
    return VerificationReport(
        passed=overall_passed,
        issues=tuple(all_issues),
        elapsed_ms=(time.monotonic() - started) * 1000,
        checker="selective_pytest",
    )


def lsp_diagnostics_verifier(
    paths: list[str],
    *,
    diagnostics_fn: Callable[[str], list[dict[str, Any]]] | None = None,
    wait_s: float = 0.0,
) -> VerificationReport:
    """Collect active LSP error diagnostics over modified paths when a provider/server is warm."""
    started = time.monotonic()
    lookup_fn = diagnostics_fn
    if lookup_fn is None:
        from openprogram.host.lsp import get_warm_diagnostics, wait_for_warming_server

        budget = min(1.5, max(0.0, float(wait_s)))
        deadline = started + budget

        def _lookup_with_wait(path: str) -> list[dict[str, Any]]:
            if budget > 0.0:
                rem = deadline - time.monotonic()
                if rem > 0.0:
                    wait_for_warming_server(path, wait_s=min(0.5, rem))
                rem2 = max(0.0, deadline - time.monotonic())
                return get_warm_diagnostics(path, wait_s=min(0.5, rem2))
            return get_warm_diagnostics(path)

        lookup_fn = _lookup_with_wait
    issues: list[VerificationIssue] = []
    for raw_path in paths:
        diags = list(lookup_fn(raw_path) or ())
        if not diags:
            continue
        for item in diags:
            sev = item.get("severity")
            if sev in (1, "error", None):
                rng = item.get("range") if isinstance(item.get("range"), dict) else {}
                start = rng.get("start") if isinstance(rng.get("start"), dict) else {}
                line = (int(start["line"]) + 1) if isinstance(start.get("line"), int) else item.get("line")
                issues.append(VerificationIssue(
                    file_path=raw_path,
                    line=line,
                    severity="error",
                    checker="lsp",
                    message=str(item.get("message") or "LSP diagnostic error")[:300],
                ))
    return VerificationReport(
        passed=not issues,
        issues=tuple(issues[:_MAX_ISSUES_PER_REPORT]),
        elapsed_ms=(time.monotonic() - started) * 1000,
        checker="lsp",
    )


def _run_builtin_warm_lsp(paths: list[str]) -> VerificationReport:
    if os.environ.get("OPENPROGRAM_AUTO_VERIFY", "1").strip() == "0":
        return VerificationReport(passed=True, checker="lsp")
    return lsp_diagnostics_verifier(paths)


_DEFAULT_REGISTRY = PostEditVerifierRegistry(register_builtin=True)


def get_verifier_registry() -> PostEditVerifierRegistry:
    return _DEFAULT_REGISTRY


_TSC_PAREN_RE = re.compile(r"^(.+?)\((\d+),(\d+)\):\s+error\s+(TS\d+:\s*.+)$")
_TSC_COLON_RE = re.compile(r"^(.+?):(\d+):(\d+)\s+-\s+error\s+(TS\d+:\s*.+)$")
_GO_VET_RE = re.compile(r"^(?:vet:\s+)?(.+?\.go):(\d+):(?:\d+:)?\s*(.+)$")
_CARGO_DIAG_RE = re.compile(r"^(.+?\.rs):(\d+):(?:\d+:)?\s*(error(?:\[[^\]]+\])?:.+)$")


def _find_project_root(file_path: str, marker: str, *, max_depth: int = 12) -> Path | None:
    try:
        cur = Path(file_path).resolve().parent
    except OSError:
        return None
    for _ in range(max_depth):
        if (cur / marker).exists():
            return cur
        if (cur / ".git").exists():
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


def _edited_resolved_set(paths: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for p in paths:
        try:
            out.add(str(Path(p).resolve()))
        except OSError:
            out.add(str(p))
    return out


def _filter_issues_to_edited(
    root_issues: list[VerificationIssue],
    edited_set: set[str],
) -> list[VerificationIssue]:
    matched: list[VerificationIssue] = []
    for iss in root_issues:
        try:
            norm = str(Path(iss.file_path).resolve())
        except OSError:
            norm = str(iss.file_path)
        if norm in edited_set:
            matched.append(iss)
    return matched


def _run_polyglot_cmd(
    cmd: list[str],
    *,
    cwd: Path,
    timeout_s: float,
    runner: Callable[..., Any] | None,
) -> Any | None:
    if runner is None:
        # An npm program is a .cmd file on Windows, which does not start by its name alone.
        cmd = node_tool_cmd(cmd)
    run_cmd = runner or _run_checker
    try:
        return run_cmd(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.2, float(timeout_s)),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None


def tsc_check_verifier(
    paths: list[str],
    *,
    timeout_s: float = 8.0,
    runner: Callable[..., Any] | None = None,
) -> VerificationReport:
    """Run bounded ``tsc --noEmit`` over TypeScript project roots for edited TS files."""
    started = time.monotonic()
    ts_exts = frozenset({".ts", ".tsx", ".mts", ".cts"})
    ts_paths = [p for p in paths if os.path.splitext(str(p))[1].lower() in ts_exts and Path(p).is_file()]
    if not ts_paths:
        return VerificationReport(passed=True, checker="tsc", elapsed_ms=(time.monotonic() - started) * 1000)

    roots: list[Path] = []
    for p in ts_paths:
        root = _find_project_root(p, "tsconfig.json")
        if root is not None and root not in roots:
            roots.append(root)
            if len(roots) >= 3:
                break
    edited_set = _edited_resolved_set(ts_paths)
    issues: list[VerificationIssue] = []
    for root in roots:
        local_tsc = root / "node_modules" / ".bin" / ("tsc.cmd" if os.name == "nt" else "tsc")
        tsc_bin = str(local_tsc) if local_tsc.is_file() else shutil.which("tsc")
        if not tsc_bin:
            continue
        proc = _run_polyglot_cmd(
            [tsc_bin, "--noEmit", "--pretty", "false"],
            cwd=root,
            timeout_s=timeout_s,
            runner=runner,
        )
        if proc is None or getattr(proc, "returncode", 0) == 0:
            continue
        combined = f"{getattr(proc, 'stdout', '') or ''}\n{getattr(proc, 'stderr', '') or ''}"
        root_issues: list[VerificationIssue] = []
        for line in combined.splitlines():
            m = _TSC_PAREN_RE.match(line.strip()) or _TSC_COLON_RE.match(line.strip())
            if m:
                raw_file, lineno, _col, msg = m.groups()
                root_issues.append(VerificationIssue(
                    file_path=str((root / raw_file).resolve()) if not os.path.isabs(raw_file) else raw_file,
                    line=int(lineno),
                    severity="error",
                    checker="tsc",
                    message=msg.strip()[:300],
                ))
        if root_issues:
            issues.extend(_filter_issues_to_edited(root_issues, edited_set))
        else:
            snippet = combined.strip()[:300] or "tsc --noEmit failed"
            issues.append(VerificationIssue(
                file_path=ts_paths[0],
                line=None,
                severity="error",
                checker="tsc",
                message=snippet,
            ))
    return VerificationReport(
        passed=not issues,
        issues=tuple(issues[:_MAX_ISSUES_PER_REPORT]),
        elapsed_ms=(time.monotonic() - started) * 1000,
        checker="tsc",
    )


def go_vet_verifier(
    paths: list[str],
    *,
    timeout_s: float = 8.0,
    runner: Callable[..., Any] | None = None,
) -> VerificationReport:
    """Run bounded ``go vet`` scoped to packages containing edited ``.go`` files."""
    started = time.monotonic()
    go_paths = [p for p in paths if str(p).lower().endswith(".go") and Path(p).is_file()]
    if not go_paths:
        return VerificationReport(passed=True, checker="go-vet", elapsed_ms=(time.monotonic() - started) * 1000)
    go_bin = shutil.which("go")
    if not go_bin and runner is None:
        return VerificationReport(passed=True, checker="go-vet", elapsed_ms=(time.monotonic() - started) * 1000)
    exe = go_bin or "go"

    pkgs_by_root: dict[Path, list[str]] = {}
    for p in go_paths:
        root = _find_project_root(p, "go.mod")
        if root is None:
            continue
        try:
            rel_dir = Path(p).resolve().parent.relative_to(root.resolve())
            pkg_spec = "." if str(rel_dir) in {"", "."} else f"./{rel_dir.as_posix()}"
        except ValueError:
            continue
        bucket = pkgs_by_root.setdefault(root, [])
        if pkg_spec not in bucket:
            bucket.append(pkg_spec)
        if len(pkgs_by_root) >= 3:
            break

    edited_set = _edited_resolved_set(go_paths)
    issues: list[VerificationIssue] = []
    for root, pkg_specs in pkgs_by_root.items():
        proc = _run_polyglot_cmd(
            [exe, "vet", *pkg_specs[:8]],
            cwd=root,
            timeout_s=timeout_s,
            runner=runner,
        )
        if proc is None or getattr(proc, "returncode", 0) == 0:
            continue
        combined = f"{getattr(proc, 'stderr', '') or ''}\n{getattr(proc, 'stdout', '') or ''}"
        root_issues: list[VerificationIssue] = []
        for line in combined.splitlines():
            m = _GO_VET_RE.match(line.strip())
            if m:
                raw_file, lineno, msg = m.groups()
                root_issues.append(VerificationIssue(
                    file_path=str((root / raw_file).resolve()) if not os.path.isabs(raw_file) else raw_file,
                    line=int(lineno),
                    severity="error",
                    checker="go-vet",
                    message=msg.strip()[:300],
                ))
        if root_issues:
            issues.extend(_filter_issues_to_edited(root_issues, edited_set))
        else:
            snippet = combined.strip()[:300] or "go vet failed"
            issues.append(VerificationIssue(
                file_path=go_paths[0],
                line=None,
                severity="error",
                checker="go-vet",
                message=snippet,
            ))
    return VerificationReport(
        passed=not issues,
        issues=tuple(issues[:_MAX_ISSUES_PER_REPORT]),
        elapsed_ms=(time.monotonic() - started) * 1000,
        checker="go-vet",
    )


def cargo_check_verifier(
    paths: list[str],
    *,
    timeout_s: float = 10.0,
    runner: Callable[..., Any] | None = None,
) -> VerificationReport:
    """Run bounded ``cargo check`` on Cargo workspaces for edited ``.rs`` files."""
    started = time.monotonic()
    rs_paths = [p for p in paths if str(p).lower().endswith(".rs") and Path(p).is_file()]
    if not rs_paths:
        return VerificationReport(passed=True, checker="cargo-check", elapsed_ms=(time.monotonic() - started) * 1000)
    cargo_bin = shutil.which("cargo")
    if not cargo_bin and runner is None:
        return VerificationReport(passed=True, checker="cargo-check", elapsed_ms=(time.monotonic() - started) * 1000)
    exe = cargo_bin or "cargo"

    roots: list[Path] = []
    for p in rs_paths:
        root = _find_project_root(p, "Cargo.toml")
        if root is not None and root not in roots:
            roots.append(root)
            if len(roots) >= 2:
                break

    edited_set = _edited_resolved_set(rs_paths)
    issues: list[VerificationIssue] = []
    for root in roots:
        proc = _run_polyglot_cmd(
            [exe, "check", "--message-format=short", "--quiet"],
            cwd=root,
            timeout_s=timeout_s,
            runner=runner,
        )
        if proc is None or getattr(proc, "returncode", 0) == 0:
            continue
        combined = f"{getattr(proc, 'stderr', '') or ''}\n{getattr(proc, 'stdout', '') or ''}"
        root_issues: list[VerificationIssue] = []
        for line in combined.splitlines():
            m = _CARGO_DIAG_RE.match(line.strip())
            if m:
                raw_file, lineno, msg = m.groups()
                root_issues.append(VerificationIssue(
                    file_path=str((root / raw_file).resolve()) if not os.path.isabs(raw_file) else raw_file,
                    line=int(lineno),
                    severity="error",
                    checker="cargo-check",
                    message=msg.strip()[:300],
                ))
        if root_issues:
            issues.extend(_filter_issues_to_edited(root_issues, edited_set))
        else:
            snippet = combined.strip()[:300] or "cargo check failed"
            issues.append(VerificationIssue(
                file_path=rs_paths[0],
                line=None,
                severity="error",
                checker="cargo-check",
                message=snippet,
            ))
    return VerificationReport(
        passed=not issues,
        issues=tuple(issues[:_MAX_ISSUES_PER_REPORT]),
        elapsed_ms=(time.monotonic() - started) * 1000,
        checker="cargo-check",
    )


def _run_selective_test_cmd(
    cmd: list[str],
    *,
    cwd: Path,
    checker: str,
    anchor_file: str,
    timeout_s: float,
    runner: Callable[..., Any] | None,
) -> list[VerificationIssue]:
    proc = _run_polyglot_cmd(cmd, cwd=cwd, timeout_s=timeout_s, runner=runner)
    if proc is None or getattr(proc, "returncode", 0) == 0:
        return []
    combined = (f"{getattr(proc, 'stdout', '') or ''}\n{getattr(proc, 'stderr', '') or ''}").strip()
    return [
        VerificationIssue(
            file_path=anchor_file,
            line=None,
            severity="error",
            checker=checker,
            message=(combined[-400:] if combined else f"{checker} failed"),
        )
    ]


def selective_js_test_verifier(
    paths: list[str],
    *,
    timeout_s: float = 10.0,
    runner: Callable[..., Any] | None = None,
) -> VerificationReport:
    """Run bounded ``vitest related`` or ``jest --findRelatedTests`` for edited JS/TS files."""
    started = time.monotonic()
    js_exts = frozenset({".ts", ".tsx", ".js", ".jsx", ".mts", ".cts"})
    js_paths = [p for p in paths if os.path.splitext(str(p))[1].lower() in js_exts and Path(p).is_file()]
    if not js_paths:
        return VerificationReport(passed=True, checker="selective_js_test", elapsed_ms=(time.monotonic() - started) * 1000)

    grouped: dict[Path, list[str]] = {}
    for p in js_paths:
        root = _find_project_root(p, "package.json")
        if root is not None:
            grouped.setdefault(root, []).append(p)

    issues: list[VerificationIssue] = []
    for root, root_files in list(grouped.items())[:2]:
        pkg_deps: set[str] = set()
        try:
            pkg = json.loads((root / "package.json").read_text(encoding="utf-8", errors="replace"))
            if isinstance(pkg, dict):
                for key in ("dependencies", "devDependencies"):
                    sec = pkg.get(key)
                    if isinstance(sec, dict):
                        pkg_deps.update(str(k).lower() for k in sec)
        except (OSError, json.JSONDecodeError):
            pass

        bin_dir = root / "node_modules" / ".bin"
        ext = ".cmd" if os.name == "nt" else ""
        vitest_local = bin_dir / f"vitest{ext}"
        jest_local = bin_dir / f"jest{ext}"
        rel_targets: list[str] = []
        for fp in root_files[:8]:
            try:
                rel_s = Path(fp).resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                rel_s = fp
            if not rel_s.startswith(("./", "/")):
                rel_s = f"./{rel_s}"
            rel_targets.append(rel_s)

        cmd: list[str] | None = None
        if vitest_local.is_file():
            cmd = [str(vitest_local), "related", *rel_targets, "--run"]
        elif jest_local.is_file():
            cmd = [str(jest_local), "--findRelatedTests", "--passWithNoTests", *rel_targets]
        elif runner is not None:
            if "vitest" in pkg_deps:
                cmd = ["vitest", "related", *rel_targets, "--run"]
            elif "jest" in pkg_deps:
                cmd = ["jest", "--findRelatedTests", "--passWithNoTests", *rel_targets]
        elif "vitest" in pkg_deps and shutil.which("npx"):
            cmd = ["npx", "--no-install", "vitest", "related", *rel_targets, "--run"]
        elif "jest" in pkg_deps and shutil.which("npx"):
            cmd = ["npx", "--no-install", "jest", "--findRelatedTests", "--passWithNoTests", *rel_targets]

        if cmd:
            issues.extend(
                _run_selective_test_cmd(
                    cmd,
                    cwd=root,
                    checker="selective_js_test",
                    anchor_file=root_files[0],
                    timeout_s=timeout_s,
                    runner=runner,
                )
            )
    return VerificationReport(
        passed=not issues,
        issues=tuple(issues[:_MAX_ISSUES_PER_REPORT]),
        elapsed_ms=(time.monotonic() - started) * 1000,
        checker="selective_js_test",
    )


def selective_go_test_verifier(
    paths: list[str],
    *,
    timeout_s: float = 10.0,
    runner: Callable[..., Any] | None = None,
) -> VerificationReport:
    """Run bounded ``go test`` on packages touched by edited ``.go`` files."""
    started = time.monotonic()
    go_paths = [p for p in paths if str(p).lower().endswith(".go") and Path(p).is_file()]
    if not go_paths:
        return VerificationReport(passed=True, checker="selective_go_test", elapsed_ms=(time.monotonic() - started) * 1000)
    go_bin = shutil.which("go")
    if not go_bin and runner is None:
        return VerificationReport(passed=True, checker="selective_go_test", elapsed_ms=(time.monotonic() - started) * 1000)
    exe = go_bin or "go"

    grouped: dict[Path, list[str]] = {}
    for p in go_paths:
        root = _find_project_root(p, "go.mod")
        if root is not None:
            grouped.setdefault(root, []).append(p)

    issues: list[VerificationIssue] = []
    for root, root_files in list(grouped.items())[:2]:
        pkgs: list[str] = []
        seen_pkgs: set[str] = set()
        resolved_root = root.resolve()
        for fp in root_files:
            try:
                rel_dir = Path(fp).resolve().parent.relative_to(resolved_root).as_posix()
            except ValueError:
                continue
            pkg = "." if rel_dir in {"", "."} else f"./{rel_dir}"
            if pkg not in seen_pkgs:
                seen_pkgs.add(pkg)
                pkgs.append(pkg)
                if len(pkgs) >= 4:
                    break
        if pkgs:
            sec = max(2, int(timeout_s))
            issues.extend(
                _run_selective_test_cmd(
                    [exe, "test", "-count=1", "-timeout", f"{sec}s", *pkgs],
                    cwd=root,
                    checker="selective_go_test",
                    anchor_file=root_files[0],
                    timeout_s=timeout_s,
                    runner=runner,
                )
            )
    return VerificationReport(
        passed=not issues,
        issues=tuple(issues[:_MAX_ISSUES_PER_REPORT]),
        elapsed_ms=(time.monotonic() - started) * 1000,
        checker="selective_go_test",
    )


def selective_cargo_test_verifier(
    paths: list[str],
    *,
    timeout_s: float = 12.0,
    runner: Callable[..., Any] | None = None,
) -> VerificationReport:
    """Run bounded ``cargo test --lib --quiet`` for Cargo roots containing edited ``.rs`` files."""
    started = time.monotonic()
    rs_paths = [p for p in paths if str(p).lower().endswith(".rs") and Path(p).is_file()]
    if not rs_paths:
        return VerificationReport(passed=True, checker="selective_cargo_test", elapsed_ms=(time.monotonic() - started) * 1000)
    cargo_bin = shutil.which("cargo")
    if not cargo_bin and runner is None:
        return VerificationReport(passed=True, checker="selective_cargo_test", elapsed_ms=(time.monotonic() - started) * 1000)
    exe = cargo_bin or "cargo"

    roots: list[Path] = []
    for p in rs_paths:
        root = _find_project_root(p, "Cargo.toml")
        if root is not None and root not in roots:
            roots.append(root)
            if len(roots) >= 2:
                break
    issues: list[VerificationIssue] = []
    for root in roots:
        issues.extend(
            _run_selective_test_cmd(
                [exe, "test", "--lib", "--quiet"],
                cwd=root,
                checker="selective_cargo_test",
                anchor_file=rs_paths[0],
                timeout_s=timeout_s,
                runner=runner,
            )
        )
    return VerificationReport(
        passed=not issues,
        issues=tuple(issues[:_MAX_ISSUES_PER_REPORT]),
        elapsed_ms=(time.monotonic() - started) * 1000,
        checker="selective_cargo_test",
    )


def _run_verifiers_in_parallel(
    specs: Sequence[tuple[float, Callable[..., VerificationReport], list[str]]],
    *,
    deadline: float,
    max_workers: int = 4,
) -> list[VerificationReport]:
    rem = deadline - time.monotonic()
    if not specs or rem <= 0.2:
        return []
    ordered: list[VerificationReport | None] = [None] * len(specs)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, len(specs)))
    futures = [
        (
            idx,
            fn,
            pool.submit(fn, target_paths, timeout_s=min(budget, max(0.5, deadline - time.monotonic()))),
        )
        for idx, (budget, fn, target_paths) in enumerate(specs)
    ]
    try:
        for idx, fn, fut in futures:
            left = max(0.1, deadline - time.monotonic())
            checker_name = getattr(fn, "__name__", "verifier")
            try:
                rep = fut.result(timeout=left)
                if isinstance(rep, VerificationReport):
                    ordered[idx] = rep
            except Exception as exc:
                _log.debug("parallel pre-finish verifier timed out or failed", exc_info=True)
                ordered[idx] = VerificationReport(
                    passed=True,
                    issues=(
                        VerificationIssue(
                            file_path="",
                            line=None,
                            severity="warning",
                            checker=checker_name,
                            message=f"verifier skipped ({type(exc).__name__})",
                        ),
                    ),
                    checker=checker_name,
                )
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return [rep for rep in ordered if rep is not None]


def default_pre_finish_verifier(paths: list[str]) -> list[VerificationReport]:
    """Bounded built-in pre-finish verification across local polyglot checks and ``mesh://`` files."""
    if os.environ.get("OPENPROGRAM_AUTO_VERIFY", "1").strip() == "0":
        return []
    total_deadline = time.monotonic() + 12.0
    local_paths, mesh_uris = _partition_local_and_mesh_paths(paths)
    reports: list[VerificationReport] = []
    static_specs: list[tuple[float, Callable[..., VerificationReport], list[str]]] = []
    if local_paths:
        reports.append(lsp_diagnostics_verifier(local_paths, wait_s=1.0))
        static_specs.extend([
            (5.0, ruff_check_verifier, local_paths),
            (6.0, tsc_check_verifier, local_paths),
            (6.0, go_vet_verifier, local_paths),
            (8.0, cargo_check_verifier, local_paths),
        ])
    if mesh_uris:
        static_specs.append((5.0, verify_mesh_paths, mesh_uris))
    if static_specs:
        reports.extend(_run_verifiers_in_parallel(static_specs, deadline=total_deadline, max_workers=4))

    rem_tests = total_deadline - time.monotonic()
    tests_flag = os.environ.get("OPENPROGRAM_PRE_FINISH_TESTS", "").strip().lower() in {"1", "true", "yes", "on"}
    pytest_flag = tests_flag or (
        os.environ.get("OPENPROGRAM_PRE_FINISH_PYTEST", "").strip().lower() in {"1", "true", "yes", "on"}
    )
    if local_paths and rem_tests > 1.5 and (pytest_flag or tests_flag):
        test_specs: list[tuple[float, Callable[..., VerificationReport], list[str]]] = []
        if pytest_flag:
            test_specs.append((10.0, selective_pytest_verifier, local_paths))
        if tests_flag:
            test_specs.extend([
                (10.0, selective_js_test_verifier, local_paths),
                (10.0, selective_go_test_verifier, local_paths),
                (10.0, selective_cargo_test_verifier, local_paths),
            ])
        reports.extend(_run_verifiers_in_parallel(test_specs, deadline=total_deadline, max_workers=3))
    return reports


def compose_verifiers(*verifiers: Callable[[list[str]], Any]) -> Callable[[list[str]], list[VerificationReport]]:
    """Run multiple mechanical verifiers over ``paths`` and return failing/all reports."""

    def _run_all(paths: list[str]) -> list[VerificationReport]:
        reports: list[VerificationReport] = []
        for fn in verifiers:
            res = _run_verifier_sync(fn, paths)
            if isinstance(res, VerificationReport):
                reports.append(res)
            elif isinstance(res, Iterable) and not isinstance(res, (str, bytes)):
                reports.extend(r for r in res if isinstance(r, VerificationReport))
        return reports

    return _run_all


def _collect_git_py_paths(wt_dir: Path, cmd: list[str], seen: set[str], out: list[str]) -> bool:
    try:
        proc = run_with_deadline(cmd, cwd=wt_dir, encoding="utf-8", errors="replace", text=True, timeout=15)
        if proc.returncode != 0:
            return False
        for rel in (proc.stdout or "").splitlines():
            rel_clean = rel.strip()
            if not rel_clean:
                continue
            cand = (wt_dir / rel_clean).resolve()
            if (
                cand.is_file()
                and cand.suffix == ".py"
                and ".git" not in cand.parts
                and ".venv" not in cand.parts
                and str(cand) not in seen
            ):
                seen.add(str(cand))
                out.append(str(cand))
        return True
    except Exception:
        _log.debug("git changed path probe failed", exc_info=True)
        return False


def _git_changed_worktree_paths(
    wt_dir: Path,
    *,
    base_branch: str | None = None,
) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    _collect_git_py_paths(
        wt_dir,
        ["git", "diff", "--name-only", "--diff-filter=ACMRTUXB", "HEAD"],
        seen,
        paths,
    )
    _collect_git_py_paths(
        wt_dir,
        ["git", "ls-files", "--others", "--exclude-standard"],
        seen,
        paths,
    )
    if paths:
        return paths

    candidates = (
        [base_branch.strip()]
        if isinstance(base_branch, str) and base_branch.strip()
        else ["origin/main", "main", "origin/master", "master", "HEAD~1"]
    )
    for ref in candidates:
        if ref.startswith("-") or any(ch.isspace() or ord(ch) < 32 for ch in ref):
            return []
        try:
            chk = run_with_deadline(
                ["git", "rev-parse", "--verify", "--quiet", "--", ref],
                cwd=wt_dir,
                encoding="utf-8", errors="replace",
                text=True,
                timeout=10,
            )
            if chk.returncode != 0:
                continue
        except Exception:
            continue
        if _collect_git_py_paths(
            wt_dir,
            ["git", "diff", "--name-only", "--diff-filter=ACMRTUXB", f"{ref}...HEAD", "--"],
            seen,
            paths,
        ):
            break
    return paths


def verify_repo_for_pr(
    repo_path: Path | str,
    *,
    verifiers: Callable[[list[str]], list[VerificationReport]] | None = None,
    changed_paths: list[str] | None = None,
    base_branch: str | None = None,
) -> dict[str, Any]:
    """Run mechanical verification gates over changed/repo files prior to PR creation."""
    wt_dir = Path(repo_path)
    target_paths = list(changed_paths or [])
    if not target_paths:
        target_paths = _git_changed_worktree_paths(wt_dir, base_branch=base_branch)
        if not target_paths:
            target_paths = [
                str(p)
                for p in sorted(wt_dir.rglob("*.py"))
                if ".git" not in p.parts and ".venv" not in p.parts
            ]
    if verifiers is not None:
        reports = list(verifiers(target_paths) or ())
    else:
        reports = [check_python_syntax(p) for p in target_paths if str(p).endswith(".py")]
        reports.append(ruff_check_verifier(target_paths))
    failed = [r for r in reports if not r.passed]
    return {
        "passed": not failed,
        "checks": len(reports),
        "failures": [
            {"checker": r.checker, "issues": [i.message for i in r.issues]}
            for r in failed
        ],
    }


def open_verified_worktree_pr(
    manager: Any,
    worktree_id: str,
    *,
    title: str,
    body: str = "",
    base_branch: str | None = None,
    draft: bool = False,
    commit_message: str | None = None,
    allow_dirty: bool = True,
    verifiers: Callable[[list[str]], list[VerificationReport]] | None = None,
    changed_paths: list[str] | None = None,
    symbol_summary_fn: Callable[[Any], str] | None = None,
    push: bool = True,
    gh_runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run mechanical verification gates over a worktree before allowing PR creation."""
    def _preflight(wt: Any) -> dict[str, Any]:
        eff_base = (
            base_branch
            or getattr(wt, "base_sha", None)
            or getattr(wt, "base_ref", None)
        )
        return verify_repo_for_pr(
            wt.worktree_path,
            verifiers=verifiers,
            changed_paths=changed_paths,
            base_branch=eff_base,
        )

    return manager.prepare_and_open_pr(
        worktree_id,
        title=title,
        body=body,
        base_branch=base_branch,
        draft=draft,
        commit_message=commit_message,
        allow_dirty=allow_dirty,
        preflight_gate=_preflight,
        summary_builder=symbol_summary_fn,
        push=push,
        gh_runner=gh_runner,
    )
