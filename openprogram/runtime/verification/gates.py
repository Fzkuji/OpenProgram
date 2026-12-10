"""Async post-edit mechanical verifiers and pre-finish turn.stop gates."""
from __future__ import annotations

import ast
import asyncio
import concurrent.futures
import inspect
import json
import logging
import os
import subprocess
import sys
import threading
import time
import tomllib
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Sequence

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
    if os.path.isabs(raw):
        return raw
    try:
        from openprogram.state.worktree.path_resolve import resolve_path

        resolved, _outside = resolve_path(raw)
        return resolved
    except Exception:
        return raw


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


def extract_edited_paths(tool_name: str, arguments: Any, result: Any = None) -> list[str]:
    """Extract edited local file paths for edit/write/apply_patch calls."""
    if tool_name not in _EDIT_TOOLS:
        return []
    details = getattr(result, "details", None)
    if isinstance(details, dict) and details.get("remote"):
        return []
    if not isinstance(arguments, dict):
        return []
    if tool_name in {"edit", "write"}:
        raw = arguments.get("file_path") or arguments.get("path")
        return [str(raw)] if isinstance(raw, str) and raw.strip() else []
    patch = arguments.get("patch")
    if not isinstance(patch, str):
        return []
    paths: list[str] = []
    for line in patch.splitlines():
        for prefix in ("*** Update File: ", "*** Add File: "):
            if line.startswith(prefix):
                target = line[len(prefix):].strip()
                if target:
                    paths.append(target)
                break
    return list(dict.fromkeys(paths))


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
        from openprogram.state.execution_facts import current_session_id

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
    """Run registered mechanical verifiers on newly edited local files."""
    if getattr(result, "is_error", False):
        return []
    raw_paths = extract_edited_paths(tool_name, arguments, result)
    if not raw_paths:
        return []
    paths = await asyncio.to_thread(_existing_local_files, raw_paths)
    if not paths:
        return []
    sid = session_id if session_id is not None else _current_session_id()
    if sid:
        (dirty_files or get_dirty_files()).mark_edited(sid, paths)
    reg = registry if registry is not None else get_verifier_registry()
    return await reg.verify_paths(paths, timeout_s=timeout_s)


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


def make_pre_finish_verification_gate(
    verifier_fn: Callable[[list[str]], Any],
    *,
    max_repairs: int = 2,
    dirty_files: SessionDirtyFiles | None = None,
) -> Callable[[Any], str | None]:
    """Build a ``turn.stop`` gate verifying dirty files before completing a turn."""
    attempts: dict[str, int] = {}
    lock = threading.Lock()
    store = dirty_files or get_dirty_files()

    def _gate(event: Any) -> str | None:
        payload = getattr(event, "payload", None) or {}
        session_id = str(payload.get("session_id") or "")
        paths = _existing_local_files(store.get_dirty(session_id))
        if not paths:
            return None
        stop_active = bool(payload.get("stop_hook_active"))
        with lock:
            if not stop_active:
                attempts[session_id] = 0
            used = attempts.get(session_id, 0)
            if used >= max_repairs:
                attempts.pop(session_id, None)
                return None
        try:
            verdict = _run_verifier_sync(verifier_fn, paths)
        except Exception:
            _log.warning("pre-finish verifier failed (fail-open)", exc_info=True)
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
            return None
        with lock:
            attempts[session_id] = attempts.get(session_id, 0) + 1
            while len(attempts) > 512:
                attempts.pop(next(iter(attempts)))
        return reason

    return _gate


_DEFAULT_REGISTRY = PostEditVerifierRegistry(register_builtin=True)
_DEFAULT_DIRTY_FILES = SessionDirtyFiles()


def get_verifier_registry() -> PostEditVerifierRegistry:
    return _DEFAULT_REGISTRY


def get_dirty_files() -> SessionDirtyFiles:
    return _DEFAULT_DIRTY_FILES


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
    run_cmd = runner or subprocess.run
    cmd = [sys.executable, "-m", "ruff", "check", "--output-format", "json", "--", *py_paths]
    try:
        proc = run_cmd(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1.0, float(timeout_s)),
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
    run_cmd = runner or subprocess.run
    cmd = [sys.executable, "-m", "pytest", "-q", "--tb=short", "--", *existing]
    try:
        proc = run_cmd(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1.0, float(timeout_s)),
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
) -> VerificationReport:
    """Collect active LSP error diagnostics over modified paths when a provider/server is warm."""
    started = time.monotonic()
    lookup_fn = diagnostics_fn
    if lookup_fn is None:
        from openprogram.host.lsp import get_warm_diagnostics

        lookup_fn = get_warm_diagnostics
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
        proc = subprocess.run(cmd, cwd=wt_dir, capture_output=True, text=True, timeout=15)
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
            chk = subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", "--", ref],
                cwd=wt_dir,
                capture_output=True,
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
