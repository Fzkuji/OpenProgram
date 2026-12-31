"""Async post-edit mechanical verifiers and pre-finish turn.stop gates."""
from __future__ import annotations

import ast
import asyncio
import concurrent.futures
import contextlib
import difflib
from contextvars import ContextVar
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
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Sequence

from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.host._platform.terminal import node_tool_cmd

_log = logging.getLogger(__name__)
_BUILTIN_MAX_BYTES = 2 * 1024 * 1024
_MAX_STRUCTURAL_SYNTAX_BYTES = 512 * 1024
_EDIT_TOOLS = frozenset({"edit", "write", "apply_patch"})
_MAX_ISSUES_PER_REPORT = 12
_DEFAULT_POST_EDIT_LSP_WAIT_S = 1.0
_MAX_LSP_WAIT_S = 1.5
_BRACE_CODE_EXTS = frozenset({
    ".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".c", ".h", ".cc", ".cpp", ".hpp",
})
_STRUCTURAL_SYNTAX_EXTS = frozenset({".py", ".pyi", ".json", ".toml", ".yaml", ".yml"}) | _BRACE_CODE_EXTS
_DEFER_INLINE_POST_EDIT_DIAGNOSTICS: ContextVar[bool] = ContextVar(
    "openprogram_defer_inline_post_edit_diagnostics",
    default=False,
)


@contextlib.contextmanager
def defer_inline_post_edit_diagnostics(enabled: bool = True) -> Iterator[None]:
    """Suppress redundant inline text diagnostics while ``tool_dispatch`` owns post-edit verification."""
    token = _DEFER_INLINE_POST_EDIT_DIAGNOSTICS.set(bool(enabled))
    try:
        yield
    finally:
        _DEFER_INLINE_POST_EDIT_DIAGNOSTICS.reset(token)


def inline_post_edit_diagnostics_deferred() -> bool:
    """Whether inline post-edit text diagnostics are deferred to ``run_post_edit_verifiers``."""
    return _DEFER_INLINE_POST_EDIT_DIAGNOSTICS.get()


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
    #: Why the checker gave no verdict. Such a report is no failure, and does not say that the files passed.
    skipped: str = ""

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


def _no_verdict(checker: str, reason: str, started: float) -> VerificationReport:
    """The report of a checker that timed out, could not start or could not read the project."""
    reason = " ".join(reason.split())[:300]
    _log.info("%s gave no verdict: %s", checker, reason)
    return VerificationReport(passed=True, elapsed_ms=(time.monotonic() - started) * 1000, checker=checker, skipped=reason)


def _read_bounded_text(path: str, *, max_bytes: int = _BUILTIN_MAX_BYTES) -> str | None:
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return None
    if not p.is_file() or st.st_size > max_bytes:
        return None
    try:
        return p.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None


def _check_balanced_delimiters(
    src: str, *, source_name: str = "syntax", ext: str = "",
) -> list[tuple[int, int, int, str, str]]:
    """Fast string/comment-aware brace/paren/bracket balance validation for C-like languages."""
    pairs = {"{": "}", "(": ")", "[": "]"}
    closing = {v: k for k, v in pairs.items()}
    stack: list[tuple[str, int, int]] = []
    line = 1
    col = 0
    i = 0
    n = len(src)
    quote = ""
    in_line_comment = False
    in_block_comment = False
    is_rust = ext == ".rs"
    is_go = ext == ".go"
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if ch == "\n":
            line += 1
            col = 0
            in_line_comment = False
            if quote == "'":
                quote = ""
            i += 1
            continue
        col += 1
        if in_line_comment:
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                col += 1
                i += 2
                continue
            i += 1
            continue
        if quote:
            if ch == "\\" and not (is_go and quote == "`"):
                if i + 1 < n and src[i + 1] == "\n":
                    line += 1
                    col = 0
                else:
                    col += 1
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line_comment = True
            col += 1
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            col += 1
            i += 2
            continue
        if ch == "'":
            if is_rust or (nxt != "" and (nxt.isalpha() or nxt == "_") and (i + 2 >= n or src[i + 2] != "'")):
                if is_rust and nxt == "\\" and i + 2 < n:
                    eol = src.find("\n", i + 2)
                    close_idx = src.find("'", i + 2, eol if eol != -1 else n)
                    if close_idx != -1 and close_idx - i <= 12:
                        col += close_idx - i
                        i = close_idx + 1
                        continue
                elif i + 2 < n and src[i + 2] == "'":
                    col += 2
                    i += 3
                    continue
                else:
                    i += 1
                    continue
            quote = ch
            i += 1
            continue
        if ch in {'"', "`"}:
            quote = ch
            i += 1
            continue
        if ch in pairs:
            stack.append((ch, line, col))
        elif ch in closing:
            expected_open = closing[ch]
            if not stack:
                return [(1, line, col, source_name, f"unmatched closing {ch!r}")]
            top_ch, _tl, _tc = stack[-1]
            if top_ch != expected_open:
                return [(1, line, col, source_name, f"mismatched delimiter: expected {pairs[top_ch]!r}, got {ch!r}")]
            stack.pop()
        i += 1
    if in_block_comment:
        return [(1, line, max(1, col), source_name, "unterminated /* block comment")]
    if quote and quote != "'":
        return [(1, line, max(1, col), source_name, f"unterminated {quote} string literal")]
    if stack:
        top_ch, tl, tc = stack[-1]
        return [(1, tl, tc, source_name, f"unclosed {top_ch!r}")]
    return []


def check_structural_syntax(
    file_path: str,
    content: str | None = None,
) -> list[tuple[int, int, int, str, str]]:
    """Run zero-latency structural syntax checks across Python, JSON, TOML, YAML, and C-like sources."""
    ext = Path(file_path).suffix.lower()
    if ext not in _STRUCTURAL_SYNTAX_EXTS:
        return []
    if isinstance(content, str):
        if len(content.encode("utf-8", errors="ignore")) > _MAX_STRUCTURAL_SYNTAX_BYTES:
            return []
        src: str | None = content.removeprefix("\ufeff")
    else:
        src = _read_bounded_text(file_path, max_bytes=_MAX_STRUCTURAL_SYNTAX_BYTES)
    if src is None:
        return []
    if ext in {".py", ".pyi"}:
        try:
            ast.parse(src, filename=str(file_path))
        except SyntaxError as exc:
            return [(1, max(1, int(exc.lineno or 1)), max(1, int(exc.offset or 1)), "syntax", str(exc.msg or exc))]
        return []
    if ext == ".json":
        try:
            json.loads(src)
        except json.JSONDecodeError as exc:
            return [(1, max(1, int(exc.lineno or 1)), max(1, int(exc.colno or 1)), "json", str(exc.msg))]
        return []
    if ext == ".toml":
        try:
            tomllib.loads(src)
        except tomllib.TOMLDecodeError as exc:
            return [(1, 1, 1, "toml", str(exc))]
        return []
    if ext in {".yaml", ".yml"}:
        try:
            import yaml

            list(yaml.safe_load_all(src))
        except ImportError:
            return []
        except Exception as exc:
            mark = getattr(exc, "problem_mark", None)
            ln = int(getattr(mark, "line", 0)) + 1 if mark is not None else 1
            col = int(getattr(mark, "column", 0)) + 1 if mark is not None else 1
            return [(1, max(1, ln), max(1, col), "yaml", str(exc))]
        return []

    try:
        from openprogram.state.code_index import check_tree_sitter_syntax

        used_ts, ts_issues = check_tree_sitter_syntax(file_path, src)
        if used_ts:
            return ts_issues
    except Exception:
        _log.debug("tree-sitter syntax check skipped for %s", file_path, exc_info=True)
    return _check_balanced_delimiters(src, source_name=ext.lstrip(".") or "syntax", ext=ext)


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
            issues.extend(rep.issues)
        elif ext == ".json":
            rep = check_json_syntax(path)
            issues.extend(rep.issues)
        elif ext == ".toml":
            rep = check_toml_syntax(path)
            issues.extend(rep.issues)
        elif ext in _STRUCTURAL_SYNTAX_EXTS:
            for sev, line, _col, source, msg in check_structural_syntax(path):
                issues.append(
                    VerificationIssue(
                        file_path=path,
                        line=line,
                        severity="error" if sev == 1 else "warning",
                        checker=source,
                        message=msg,
                    )
                )
        else:
            continue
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


def _existing_local_files(paths: Iterable[str]) -> list[str]:
    out: list[str] = []
    for p in paths:
        p = str(p or "").strip()
        if not p:
            continue
        candidate = _resolve_local_path(p)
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
                extensions=_STRUCTURAL_SYNTAX_EXTS,
                timeout_s=2.0,
                priority=10,
            )
            self.register(
                "lsp",
                _run_builtin_warm_lsp,
                timeout_s=2.0,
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
    """Extract edited file paths for edit/write/apply_patch calls."""
    if tool_name not in _EDIT_TOOLS:
        return []
    if not isinstance(arguments, dict):
        return []
    details = getattr(result, "details", None)
    if isinstance(details, dict) and details.get("remote"):
        return []
    if tool_name in {"edit", "write"}:
        raw = arguments.get("file_path") or arguments.get("path")
        return [raw] if isinstance(raw, str) and raw.strip() else []
    changes = _FILE_CHANGES(tool_name, arguments) if _FILE_CHANGES is not None else None
    return list(dict.fromkeys(
        change.moved_to or change.path
        for change in changes or ()
        if change.kind != "delete" and change.path
    ))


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
    extra_edits: Sequence[tuple[str, Any, Any]] | None = None,
    session_id: str | None = None,
    registry: PostEditVerifierRegistry | None = None,
    dirty_files: SessionDirtyFiles | None = None,
    timeout_s: float = 3.0,
) -> list[VerificationReport]:
    """Run registered mechanical verifiers on newly edited files."""
    raw_paths: list[str] = []
    if extra_edits:
        for edit_name, edit_args, edit_result in extra_edits:
            if getattr(edit_result, "is_error", False):
                continue
            raw_paths.extend(extract_edited_paths(edit_name, edit_args, edit_result))
    if not getattr(result, "is_error", False):
        raw_paths.extend(extract_edited_paths(tool_name, arguments, result))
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


#: A test run fails as a whole, not on a line. These run only when their environment variable asks for them.
_TEST_CHECKERS = frozenset({"pytest", "selective_js_test", "selective_go_test", "selective_cargo_test"})


def _file_key(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _lines_changed_in(session_id: str, turn_ids: Sequence[str]) -> dict[str, set[int]]:
    """The lines these turns changed, by file: from what their records hold of it before the first of them."""
    from openprogram.state.store import default_store
    from openprogram.state.store.snapshot.checkpoint import CheckpointStore
    from openprogram.state.store.snapshot.checkpoint.store import text_lines

    journal = CheckpointStore(default_store()._session_dir(session_id))
    before: dict[str, bytes | None] = {}
    for turn_id in turn_ids:
        rows = [
            (_file_key(row["path"]), row.get("before") or {}, row.get("after") or {})
            for row in journal.list_file_history(turn_id)
        ]
        read = journal.content_reader(turn_id, [old for _key, old, _new in rows])
        # A file that was moved is a new file and one that is gone.
        gone = b"".join(read(old) or b"" for _key, old, new in rows if new.get("kind") in {"absent", "mesh_absent"})
        for key, old, _new in rows:
            held = read(old)
            before.setdefault(key, None if held is None else held or gone)
    changed: dict[str, set[int]] = {}
    for key, old in before.items():
        if old is None:
            continue
        try:
            now = Path(key).read_bytes()
        except OSError:
            continue
        steps = difflib.SequenceMatcher(a=text_lines(old), b=text_lines(now)).get_opcodes()
        changed[key] = {line + 1 for tag, _i, _j, start, end in steps if tag != "equal" for line in range(start, end)}
    return changed


def _reason_to_go_on(verdict: Any, session_id: str, turn_ids: Sequence[str]) -> str:
    """What the checks found on the lines these turns changed, or nothing."""
    if isinstance(verdict, str):
        return verdict.strip()
    reports = [verdict] if isinstance(verdict, VerificationReport) else list(verdict or ())
    failed = [report for report in reports if isinstance(report, VerificationReport) and not report.passed]
    if not failed:
        return ""
    changed = _lines_changed_in(session_id, turn_ids)
    return format_verification_attachment(
        replace(report, issues=tuple(
            issue for issue in report.issues
            if issue.checker in _TEST_CHECKERS or issue.line in changed.get(_file_key(issue.file_path), ())
        )) for report in failed
    )


def make_pre_finish_verification_gate(
    verifier_fn: Callable[[list[str]], Any],
    *,
    max_repairs: int = 2,
    dirty_files: SessionDirtyFiles | None = None,
) -> Callable[[Any], str | None]:
    """Build a ``turn.stop`` gate verifying dirty files before completing a turn.

    Only a problem on a line this turn or its repairs changed starts a repair."""
    attempts: dict[str, int] = {}
    turns: dict[str, list[str]] = {}  # the turn and its repairs
    lock = threading.Lock()
    store = dirty_files or get_dirty_files()

    def _done(session_id: str) -> None:
        store.clear(session_id)
        with lock:
            for kept in (attempts, turns):
                kept.pop(session_id, None)

    def _gate(event: Any) -> str | None:
        payload = getattr(event, "payload", None) or {}
        session_id = str(payload.get("session_id") or "")
        with lock:
            if not payload.get("stop_hook_active"):
                attempts[session_id] = 0
                turns[session_id] = []
            turns.setdefault(session_id, []).append(str(payload.get("assistant_msg_id") or ""))
            used = attempts.get(session_id, 0)
            turn_ids = list(turns[session_id])
            for kept in (attempts, turns):
                while len(kept) > 512:
                    kept.pop(next(iter(kept)))
        paths = _existing_local_files(store.get_dirty(session_id))
        if not paths or used >= max_repairs:
            _done(session_id)
            return None
        try:
            reason = _reason_to_go_on(_run_verifier_sync(verifier_fn, paths), session_id, turn_ids)
        except Exception:
            _log.warning("pre-finish verifier failed (fail-open)", exc_info=True)
            reason = ""
        if not reason:
            _done(session_id)
            return None
        with lock:
            attempts[session_id] = used + 1
        return reason

    return _gate


_DEFAULT_DIRTY_FILES = SessionDirtyFiles()


def get_dirty_files() -> SessionDirtyFiles:
    return _DEFAULT_DIRTY_FILES


def _run_checker(cmd: list[str], *, capture_output: bool = True, **options: Any) -> subprocess.CompletedProcess:
    """``subprocess.run`` for a checker, whose time limit ends every process it started."""
    del capture_output  # Always captured.
    return run_with_deadline(cmd, **options)


def _main_checkout_from_gitfile(git_file: Path) -> Path | None:
    """Resolve the main repository root from a linked worktree's ``.git`` file."""
    if not git_file.is_file():
        return None
    try:
        first_line = git_file.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    prefix = "gitdir:"
    if not first_line.lower().startswith(prefix):
        return None
    raw_dir = first_line[len(prefix):].strip()
    if not raw_dir:
        return None
    git_dir = Path(raw_dir)
    if not git_dir.is_absolute():
        git_dir = (git_file.parent / git_dir).resolve()
    else:
        git_dir = git_dir.resolve()
    # Linked worktrees have gitdir ``<main>/.git/worktrees/<name>``.
    if git_dir.parent.name == "worktrees" and git_dir.parent.parent.name == ".git":
        main_root = git_dir.parent.parent.parent
        if main_root.is_dir():
            return main_root
    return None


def _iter_project_venvs(paths: Sequence[str], *, max_depth: int = 12) -> Iterator[Path]:
    """Yield target repo virtualenvs (``.venv``, ``venv``) upward from ``paths`` (including linked worktree roots)."""
    seen: set[Path] = set()
    main_roots: list[Path] = []
    for raw in paths:
        try:
            cur = Path(raw).resolve()
        except OSError:
            continue
        if cur.is_file():
            cur = cur.parent
        for _ in range(max_depth):
            for venv_name in (".venv", "venv"):
                cand = cur / venv_name
                if cand not in seen and cand.is_dir():
                    seen.add(cand)
                    yield cand
            git_marker = cur / ".git"
            if git_marker.exists():
                main_root = _main_checkout_from_gitfile(git_marker)
                if main_root is not None and main_root not in main_roots:
                    main_roots.append(main_root)
                break
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
    for main_root in main_roots:
        for venv_name in (".venv", "venv"):
            cand = main_root / venv_name
            if cand not in seen and cand.is_dir():
                seen.add(cand)
                yield cand


def _venv_tool_binary(venv_dir: Path, tool_name: str) -> Path | None:
    """Return ``<venv>/bin/<tool>`` (or Windows ``Scripts/<tool>.exe|.cmd``) if present."""
    if os.name == "nt":
        scripts = venv_dir / "Scripts"
        for suffix in (".exe", ".cmd", ".bat", ""):
            cand = scripts / f"{tool_name}{suffix}"
            if cand.is_file():
                return cand
        return None
    bin_dir = venv_dir / "bin"
    cand = bin_dir / tool_name
    if cand.is_file():
        return cand
    if tool_name == "python":
        cand3 = bin_dir / "python3"
        if cand3.is_file():
            return cand3
    return None


def _env_venv_dir() -> Path | None:
    raw = os.environ.get("VIRTUAL_ENV", "").strip()
    if not raw:
        return None
    cand = Path(raw)
    return cand if cand.is_dir() else None


def _find_python_project_root(paths: Sequence[str], *, max_depth: int = 12) -> Path | None:
    markers = ("pyproject.toml", "ruff.toml", ".ruff.toml", "pytest.ini", "setup.cfg", ".git")
    for raw in paths:
        try:
            cur = Path(raw).resolve().parent
        except OSError:
            continue
        for _ in range(max_depth):
            if any((cur / marker).exists() for marker in markers):
                return cur
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
    return None


def _resolve_ruff_cmd(py_paths: Sequence[str]) -> list[str]:
    """Resolve ``ruff`` from target repo ``.venv``, ``VIRTUAL_ENV``, PATH, or fallback Python."""
    project_venvs = list(_iter_project_venvs(py_paths))
    for venv_dir in project_venvs:
        ruff_bin = _venv_tool_binary(venv_dir, "ruff")
        if ruff_bin is not None:
            return [str(ruff_bin)]
    env_venv = _env_venv_dir()
    if env_venv is not None:
        ruff_bin = _venv_tool_binary(env_venv, "ruff")
        if ruff_bin is not None:
            return [str(ruff_bin)]
    which_ruff = shutil.which("ruff")
    if which_ruff:
        return [which_ruff]
    for venv_dir in project_venvs:
        py_bin = _venv_tool_binary(venv_dir, "python")
        if py_bin is not None:
            return [str(py_bin), "-m", "ruff"]
    if env_venv is not None:
        py_bin = _venv_tool_binary(env_venv, "python")
        if py_bin is not None:
            return [str(py_bin), "-m", "ruff"]
    return [sys.executable, "-m", "ruff"]


def _resolve_pytest_cmd(test_paths: Sequence[str]) -> tuple[list[str], bool]:
    """Resolve ``pytest`` from target repo ``.venv`` or ``VIRTUAL_ENV`` before ``sys.executable``.

    Returns ``(command_prefix, direct_binary)`` where ``direct_binary`` indicates a standalone
    ``pytest`` entry script (needing ``PYTHONUTF8=1`` in env for UTF-8 mode on Windows).
    """
    for venv_dir in _iter_project_venvs(test_paths):
        pytest_bin = _venv_tool_binary(venv_dir, "pytest")
        if pytest_bin is not None:
            return [str(pytest_bin)], True
        py_bin = _venv_tool_binary(venv_dir, "python")
        if py_bin is not None:
            return [str(py_bin), "-X", "utf8", "-m", "pytest"], False
    env_venv = _env_venv_dir()
    if env_venv is not None:
        pytest_bin = _venv_tool_binary(env_venv, "pytest")
        if pytest_bin is not None:
            return [str(pytest_bin)], True
        py_bin = _venv_tool_binary(env_venv, "python")
        if py_bin is not None:
            return [str(py_bin), "-X", "utf8", "-m", "pytest"], False
    return [sys.executable, "-X", "utf8", "-m", "pytest"], False


def ruff_check_verifier(
    paths: list[str],
    *,
    timeout_s: float = 10.0,
    runner: Callable[..., Any] | None = None,
) -> VerificationReport:
    """Run bounded ``ruff check`` over modified Python files."""
    started = time.monotonic()
    py_paths = [p for p in paths if str(p).lower().endswith((".py", ".pyi")) and Path(p).is_file()]
    if not py_paths:
        return VerificationReport(passed=True, checker="ruff", elapsed_ms=(time.monotonic() - started) * 1000)
    run_cmd = runner or _run_checker
    cmd = [*_resolve_ruff_cmd(py_paths), "check", "--output-format", "json", "--", *py_paths]
    root = _find_python_project_root(py_paths)
    eff_cwd = str(root) if root is not None else str(Path(py_paths[0]).resolve().parent)
    run_kwargs: dict[str, Any] = {
        "cwd": eff_cwd,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": max(0.2, float(timeout_s)),
    }
    try:
        proc = run_cmd(cmd, **run_kwargs)
    except Exception as exc:
        return _no_verdict("ruff", f"{type(exc).__name__}: {exc}", started)
    issues: list[VerificationIssue] = []
    if getattr(proc, "returncode", 0) != 0:
        stdout = str(getattr(proc, "stdout", "") or "")
        try:
            found = json.loads(stdout or "[]")
        except ValueError:
            found = []
        for entry in found if isinstance(found, list) else []:
            if not isinstance(entry, dict):
                continue
            loc = entry.get("location") if isinstance(entry.get("location"), dict) else {}
            issues.append(VerificationIssue(
                file_path=str(entry.get("filename") or py_paths[0]),
                line=loc.get("row"),
                severity="error",
                checker="ruff",
                message=f"{entry.get('code') or 'syntax'}: {entry.get('message', '')}".strip(),
            ))
        if not issues:  # not installed, or its configuration cannot be read
            return _no_verdict("ruff", str(getattr(proc, "stderr", "") or stdout or "failed"), started)
    return VerificationReport(
        passed=not issues,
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
    cmd_prefix, direct_bin = _resolve_pytest_cmd(existing)
    cmd = [*cmd_prefix, "-q", "--tb=short", "--disable-warnings", "--", *existing]
    root = _find_python_project_root(existing)
    eff_cwd = str(root) if root is not None else str(Path(existing[0]).resolve().parent)
    run_kwargs: dict[str, Any] = {
        "cwd": eff_cwd,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": max(0.2, float(timeout_s)),
    }
    if direct_bin:
        run_kwargs["env"] = {**os.environ, "PYTHONUTF8": "1"}
    try:
        proc = run_cmd(cmd, **run_kwargs)
    except FileNotFoundError:
        return VerificationReport(passed=True, checker="pytest", elapsed_ms=(time.monotonic() - started) * 1000)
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
    raw_stderr = str(getattr(proc, "stderr", "") or "")
    raw_stdout = str(getattr(proc, "stdout", "") or "")
    if not raw_stdout.strip() and "no module named pytest" in raw_stderr.lower():
        return VerificationReport(passed=True, checker="pytest", elapsed_ms=(time.monotonic() - started) * 1000)
    snippet = (raw_stdout or raw_stderr or "pytest failed").strip()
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


def _format_related_info_suffix(item: dict[str, Any]) -> str:
    related = item.get("relatedInformation")
    if not isinstance(related, list) or not related:
        return ""
    first = related[0]
    if not isinstance(first, dict):
        return ""
    rel_msg = " ".join(str(first.get("message") or "").split()).strip()
    loc = first.get("location") if isinstance(first.get("location"), dict) else {}
    rel_uri = str(loc.get("uri") or "")
    rel_rng = loc.get("range") if isinstance(loc.get("range"), dict) else {}
    rel_start = rel_rng.get("start") if isinstance(rel_rng.get("start"), dict) else {}
    rel_line = (int(rel_start["line"]) + 1) if isinstance(rel_start.get("line"), int) else None
    rel_name = os.path.basename(rel_uri.rstrip("/")) if rel_uri else ""
    where = f"{rel_name}:{rel_line}" if rel_name and rel_line is not None else rel_name
    if where and rel_msg:
        return f" (related {where}: {rel_msg})"
    if rel_msg:
        return f" (related: {rel_msg})"
    return ""


def _post_edit_lsp_wait_s() -> float:
    raw = os.environ.get("OPENPROGRAM_POST_EDIT_LSP_WAIT_S", "")
    if not raw.strip():
        return _DEFAULT_POST_EDIT_LSP_WAIT_S
    try:
        return min(_MAX_LSP_WAIT_S, max(0.0, float(raw)))
    except ValueError:
        return _DEFAULT_POST_EDIT_LSP_WAIT_S


def lsp_diagnostics_verifier(
    paths: list[str],
    *,
    diagnostics_fn: Callable[[str], list[dict[str, Any]]] | None = None,
    wait_s: float = 0.0,
    wait_for_warming: bool = True,
) -> VerificationReport:
    """Collect active LSP error diagnostics over modified paths when a provider/server is warm."""
    started = time.monotonic()
    lookup_fn = diagnostics_fn
    if lookup_fn is None:
        from openprogram.host.lsp import get_warm_diagnostics, wait_for_warming_server

        budget = min(_MAX_LSP_WAIT_S, max(0.0, float(wait_s)))
        deadline = started + budget

        def _lookup_with_wait(path: str) -> list[dict[str, Any]]:
            if budget > 0.0:
                if wait_for_warming:
                    rem = deadline - time.monotonic()
                    if rem > 0.0:
                        wait_for_warming_server(path, wait_s=min(0.5, rem))
                rem2 = max(0.0, deadline - time.monotonic())
                return get_warm_diagnostics(path, wait_s=rem2)
            return get_warm_diagnostics(path)

        lookup_fn = _lookup_with_wait
    issues: list[VerificationIssue] = []
    for raw_path in paths:
        diags = list(lookup_fn(raw_path) or ())
        if not diags:
            continue
        for item in diags:
            if not isinstance(item, dict):
                continue
            sev = item.get("severity")
            if sev in (1, "error", None):
                rng = item.get("range") if isinstance(item.get("range"), dict) else {}
                start = rng.get("start") if isinstance(rng.get("start"), dict) else {}
                line = (int(start["line"]) + 1) if isinstance(start.get("line"), int) else item.get("line")
                base_msg = " ".join(str(item.get("message") or "LSP diagnostic error").split())
                msg = f"{base_msg}{_format_related_info_suffix(item)}"
                issues.append(VerificationIssue(
                    file_path=raw_path,
                    line=line,
                    severity="error",
                    checker="lsp",
                    message=msg[:300],
                ))
    return VerificationReport(
        passed=not issues,
        issues=tuple(issues),
        elapsed_ms=(time.monotonic() - started) * 1000,
        checker="lsp",
    )


def _run_builtin_warm_lsp(paths: list[str]) -> VerificationReport:
    if (
        os.environ.get("OPENPROGRAM_AUTO_VERIFY", "1").strip() == "0"
        or os.environ.get("OPENPROGRAM_POST_EDIT_DIAGNOSTICS", "1").strip() == "0"
    ):
        return VerificationReport(passed=True, checker="lsp")
    return lsp_diagnostics_verifier(paths, wait_s=_post_edit_lsp_wait_s(), wait_for_warming=False)


_DEFAULT_REGISTRY = PostEditVerifierRegistry(register_builtin=True)


def get_verifier_registry() -> PostEditVerifierRegistry:
    return _DEFAULT_REGISTRY


_TSC_PAREN_RE = re.compile(r"^(.+?)\((\d+),\d+\):\s+error\s+(TS\d+:\s*.+)$")
_TSC_COLON_RE = re.compile(r"^(.+?):(\d+):\d+\s+-\s+error\s+(TS\d+:\s*.+)$")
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
) -> Any | str:
    """The finished process, or why it did not finish."""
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
    except subprocess.TimeoutExpired:
        return f"it did not end within {timeout_s:.0f} s"
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"


def _compiler_report(
    checker: str,
    commands: Sequence[tuple[Path, list[str]]],
    patterns: Sequence[re.Pattern[str]],
    edited: Sequence[str],
    *,
    started: float,
    timeout_s: float,
    runner: Callable[..., Any] | None,
) -> VerificationReport:
    """Run one command in each project folder and report what it says about the edited files."""
    edited_set = _edited_resolved_set(edited)
    issues: list[VerificationIssue] = []
    skipped: list[str] = []
    for root, cmd in commands:
        proc = _run_polyglot_cmd(cmd, cwd=root, timeout_s=timeout_s, runner=runner)
        if isinstance(proc, str):
            skipped.append(proc)
            continue
        if getattr(proc, "returncode", 0) == 0:
            continue
        combined = f"{getattr(proc, 'stdout', '') or ''}\n{getattr(proc, 'stderr', '') or ''}"
        root_issues: list[VerificationIssue] = []
        for line in combined.splitlines():
            m = next(filter(None, (pattern.match(line.strip()) for pattern in patterns)), None)
            if m:
                raw_file, lineno, msg = m.groups()
                root_issues.append(VerificationIssue(
                    file_path=raw_file if os.path.isabs(raw_file) else str((root / raw_file).resolve()),
                    line=int(lineno),
                    severity="error",
                    checker=checker,
                    message=msg.strip()[:300],
                ))
        if root_issues:
            issues.extend(_filter_issues_to_edited(root_issues, edited_set))
        else:  # it failed over the project, not over a file
            skipped.append(combined.strip() or "it failed without a message")
    if skipped and not issues:
        return _no_verdict(checker, "; ".join(skipped), started)
    return VerificationReport(
        passed=not issues,
        issues=tuple(issues),
        elapsed_ms=(time.monotonic() - started) * 1000,
        checker=checker,
    )


# Checks the edited files alone; tsc checks a whole project, which takes longer than a turn can wait.
# What they import is loaded with them. A file that can declare names without being imported is added.
_CHECK_EDITED_TS = r"""
const [lib, config, ...edited] = process.argv.slice(1);
const ts = require(lib);
const text = (message) => ts.flattenDiagnosticMessageText(message, " ");
const key = (name) => {
  const path = name.replace(/\\/g, "/");
  return ts.sys.useCaseSensitiveFileNames ? path : path.toLowerCase();
};
const project = ts.getParsedCommandLineOfConfigFile(config, { noEmit: true, incremental: false, composite: false }, {
  ...ts.sys,
  onUnRecoverableConfigFileDiagnostic: (found) => { throw new Error(text(found.messageText)); },
});
const own = new Set(project.fileNames.map(key));
const files = edited.filter((name) => own.has(key(name)));
if (!files.length) throw new Error("its tsconfig.json does not include the edited files");
const unasked = (name) => {
  if (/\.d\.[cm]?ts$/.test(name)) return true;
  const source = ts.sys.readFile(name) ?? "";
  return /\bdeclare\s+(global|module)\b/.test(source) || !/^\s*(import|export)\b/m.test(source);
};
const program = ts.createProgram([...files, ...project.fileNames.filter(unasked)], project.options);
const lines = files.flatMap((name) => {
  const source = program.getSourceFile(name);
  return [...program.getSyntacticDiagnostics(source), ...program.getSemanticDiagnostics(source)].map((found) => {
    const at = source.getLineAndCharacterOfPosition(found.start ?? 0);
    return `${name}(${at.line + 1},${at.character + 1}): error TS${found.code}: ${text(found.messageText)}`;
  });
});
process.stdout.write(lines.join("\n"));
process.exitCode = lines.length ? 1 : 0;
"""


def _tsc_command(config: Path, edited: list[str]) -> list[str] | None:
    """How to type-check ``edited`` with the TypeScript of its project, None without one.

    In a workspace TypeScript is installed further up, in the repository's own folder."""
    name = "tsc.cmd" if os.name == "nt" else "tsc"
    lib = Path("node_modules", "typescript", "lib", "typescript.js")
    if (folder := _find_project_root(str(config), str(lib))) is not None:
        return ["node", "-e", _CHECK_EDITED_TS, str(folder / lib), str(config), *edited]
    folder = _find_project_root(str(config), str(Path("node_modules", ".bin", name)))
    tsc = str(folder / "node_modules" / ".bin" / name) if folder is not None else shutil.which("tsc")
    return [tsc, "--noEmit", "--pretty", "false"] if tsc else None


def tsc_check_verifier(
    paths: list[str],
    *,
    timeout_s: float = 10.0,
    runner: Callable[..., Any] | None = None,
) -> VerificationReport:
    """Type-check the edited TypeScript files with the TypeScript of their project."""
    started = time.monotonic()
    by_root: dict[Path, list[str]] = {}
    for path in paths:
        if os.path.splitext(str(path))[1].lower() in {".ts", ".tsx", ".mts", ".cts"} and Path(path).is_file():
            root = _find_project_root(path, "tsconfig.json")
            if root is not None:
                by_root.setdefault(root, []).append(str(Path(path).resolve()))
    commands = [
        (root, cmd) for root, edited in list(by_root.items())[:3]
        if (cmd := _tsc_command(root / "tsconfig.json", edited)) is not None
    ]
    if by_root and not commands:
        return _no_verdict("tsc", "TypeScript is not installed in the project", started)
    return _compiler_report(
        "tsc", commands, (_TSC_PAREN_RE, _TSC_COLON_RE), [path for edited in by_root.values() for path in edited],
        started=started, timeout_s=timeout_s, runner=runner,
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
        return _no_verdict("go-vet", "go is not installed", started)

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
    return _compiler_report(
        "go-vet", [(root, [go_bin or "go", "vet", *specs[:8]]) for root, specs in pkgs_by_root.items()],
        (_GO_VET_RE,), go_paths, started=started, timeout_s=timeout_s, runner=runner,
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
        return _no_verdict("cargo-check", "cargo is not installed", started)
    roots = list(dict.fromkeys(
        root for p in rs_paths if (root := _find_project_root(p, "Cargo.toml")) is not None
    ))[:2]
    return _compiler_report(
        "cargo-check",
        [(root, [cargo_bin or "cargo", "check", "--message-format=short", "--quiet"]) for root in roots],
        (_CARGO_DIAG_RE,), rs_paths, started=started, timeout_s=timeout_s, runner=runner,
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
    if isinstance(proc, str) or getattr(proc, "returncode", 0) == 0:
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
                ordered[idx] = _no_verdict(checker_name, type(exc).__name__, time.monotonic())
    finally:
        all_done = all(fut.done() for _idx, _fn, fut in futures)
        pool.shutdown(wait=all_done, cancel_futures=not all_done)
    return [rep for rep in ordered if rep is not None]


def default_pre_finish_verifier(paths: list[str]) -> list[VerificationReport]:
    """Bounded built-in pre-finish verification with polyglot checks."""
    if os.environ.get("OPENPROGRAM_AUTO_VERIFY", "1").strip() == "0":
        return []
    total_deadline = time.monotonic() + 12.0
    paths = _existing_local_files(paths)
    if not paths:
        return []
    reports = [lsp_diagnostics_verifier(paths, wait_s=_MAX_LSP_WAIT_S)]
    static_specs: list[tuple[float, Callable[..., VerificationReport], list[str]]] = [
        (5.0, ruff_check_verifier, paths),
        (10.0, tsc_check_verifier, paths),
        (6.0, go_vet_verifier, paths),
        (8.0, cargo_check_verifier, paths),
    ]
    reports.extend(_run_verifiers_in_parallel(static_specs, deadline=total_deadline, max_workers=4))

    rem_tests = total_deadline - time.monotonic()
    tests_flag = os.environ.get("OPENPROGRAM_PRE_FINISH_TESTS", "").strip().lower() in {"1", "true", "yes", "on"}
    pytest_flag = tests_flag or (
        os.environ.get("OPENPROGRAM_PRE_FINISH_PYTEST", "").strip().lower() in {"1", "true", "yes", "on"}
    )
    if rem_tests > 1.5 and (pytest_flag or tests_flag):
        test_specs: list[tuple[float, Callable[..., VerificationReport], list[str]]] = []
        if pytest_flag:
            test_specs.append((10.0, selective_pytest_verifier, paths))
        if tests_flag:
            test_specs.extend([
                (10.0, selective_js_test_verifier, paths),
                (10.0, selective_go_test_verifier, paths),
                (10.0, selective_cargo_test_verifier, paths),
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


_PR_VERIFY_EXTS = frozenset({
    ".py", ".pyi",
    ".ts", ".tsx", ".js", ".jsx", ".mts", ".cts",
    ".go", ".rs",
    ".json", ".toml",
})
_PR_SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__",
    "dist", "build", "target", ".next",
})


def _collect_git_verify_paths(wt_dir: Path, cmd: list[str], seen: set[str], out: list[str]) -> bool:
    try:
        wt_root = wt_dir.resolve()
        proc = run_with_deadline(cmd, cwd=wt_dir, encoding="utf-8", errors="replace", text=True, timeout=15)
        if proc.returncode != 0:
            return False
        for rel in (proc.stdout or "").splitlines():
            rel_clean = rel.strip()
            if not rel_clean:
                continue
            cand = (wt_dir / rel_clean).resolve()
            if not cand.is_file() or cand.suffix.lower() not in _PR_VERIFY_EXTS:
                continue
            try:
                rel_parts = cand.relative_to(wt_root).parts
            except ValueError:
                rel_parts = cand.parts
            if any(part in _PR_SKIP_DIRS for part in rel_parts):
                continue
            cand_s = str(cand)
            if cand_s not in seen:
                seen.add(cand_s)
                out.append(cand_s)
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
    _collect_git_verify_paths(
        wt_dir,
        ["git", "diff", "--name-only", "--diff-filter=ACMRTUXB", "HEAD"],
        seen,
        paths,
    )
    _collect_git_verify_paths(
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
                ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                cwd=wt_dir,
                encoding="utf-8", errors="replace",
                text=True,
                timeout=10,
            )
            if chk.returncode != 0:
                continue
        except Exception:
            continue
        if _collect_git_verify_paths(
            wt_dir,
            ["git", "diff", "--name-only", "--diff-filter=ACMRTUXB", f"{ref}...HEAD", "--"],
            seen,
            paths,
        ):
            break
    return paths


def _walk_repo_verify_paths(wt_dir: Path, *, max_files: int = 500) -> list[str]:
    collected: list[str] = []
    for cur_root, dirs, files in os.walk(wt_dir, topdown=True):
        dirs[:] = sorted(d for d in dirs if d not in _PR_SKIP_DIRS)
        for fname in sorted(files):
            if os.path.splitext(fname)[1].lower() not in _PR_VERIFY_EXTS:
                continue
            collected.append(str((Path(cur_root) / fname).resolve()))
            if len(collected) >= max_files:
                return collected
    return collected


def verify_repo_for_pr(
    repo_path: Path | str,
    *,
    verifiers: Callable[[list[str]], list[VerificationReport]] | None = None,
    changed_paths: list[str] | None = None,
    base_branch: str | None = None,
) -> dict[str, Any]:
    """Run polyglot mechanical verification gates over changed/repo files prior to PR creation."""
    wt_dir = Path(repo_path)
    target_paths = list(changed_paths or [])
    if not target_paths:
        target_paths = _git_changed_worktree_paths(wt_dir, base_branch=base_branch)
        if not target_paths:
            target_paths = _walk_repo_verify_paths(wt_dir)
    if verifiers is not None:
        reports = list(verifiers(target_paths) or ())
    else:
        reports = [_run_builtin_syntax(target_paths)]
        specs: list[tuple[float, Callable[..., VerificationReport], list[str]]] = []
        if any(os.path.splitext(str(p))[1].lower() in {".py", ".pyi"} for p in target_paths):
            specs.append((10.0, ruff_check_verifier, target_paths))
        if any(Path(p).name.startswith("test_") and str(p).lower().endswith(".py") for p in target_paths):
            specs.append((20.0, targeted_pytest_verifier, target_paths))
        if any(os.path.splitext(str(p))[1].lower() in {".ts", ".tsx", ".mts", ".cts"} for p in target_paths):
            specs.append((10.0, tsc_check_verifier, target_paths))
        if any(str(p).lower().endswith(".go") for p in target_paths):
            specs.append((10.0, go_vet_verifier, target_paths))
        if any(str(p).lower().endswith(".rs") for p in target_paths):
            specs.append((12.0, cargo_check_verifier, target_paths))
        if len(specs) == 1:
            budget, fn, v_paths = specs[0]
            reports.append(fn(v_paths, timeout_s=budget))
        elif specs:
            reports.extend(
                _run_verifiers_in_parallel(
                    specs,
                    deadline=time.monotonic() + 25.0,
                    max_workers=min(4, len(specs)),
                )
            )
    failed = [r for r in reports if not r.passed]
    return {
        "passed": not failed,
        "checks": sum(not r.skipped for r in reports),
        "skipped": [{"checker": r.checker, "reason": r.skipped} for r in reports if r.skipped],
        "failures": [
            {"checker": r.checker, "issues": [i.message for i in r.issues[:_MAX_ISSUES_PER_REPORT]]}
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
