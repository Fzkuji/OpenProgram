"""Best-effort post-edit warm LSP, repo index synchronization, and instant syntax/LSP diagnostics."""
from __future__ import annotations

import ast
import json
import logging
import os
from pathlib import Path
import tomllib
from typing import Any

_log = logging.getLogger(__name__)
_MAX_SYNTAX_CHECK_BYTES = 512 * 1024


def _read_text_for_syntax_check(file_path: str, content: str | None) -> str | None:
    if isinstance(content, str):
        if len(content.encode("utf-8", errors="ignore")) > _MAX_SYNTAX_CHECK_BYTES:
            return None
        # A patch hands over the file's byte order mark, which no parser below takes.
        return content.removeprefix("\ufeff")
    try:
        st = os.stat(file_path)
    except OSError:
        return None
    if st.st_size > _MAX_SYNTAX_CHECK_BYTES:
        return None
    try:
        with open(file_path, "r", encoding="utf-8-sig", errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


_BRACE_CODE_EXTS = frozenset({
    ".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".c", ".h", ".cc", ".cpp", ".hpp",
})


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


def _check_structural_syntax(file_path: str, content: str | None) -> list[tuple[int, int, int, str, str]]:
    ext = Path(file_path).suffix.lower()
    supported = {".py", ".pyi", ".json", ".toml", ".yaml", ".yml"} | _BRACE_CODE_EXTS
    if ext not in supported:
        return []
    src = _read_text_for_syntax_check(file_path, content)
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


def collect_post_edit_diagnostics(
    file_path: str,
    *,
    content: str | None = None,
    deleted: bool = False,
    warm_wait_s: float = 0.15,
    max_items: int = 8,
) -> str:
    """Collect zero-latency AST/JSON/TOML syntax errors + already-warm LSP diagnostics for edited files."""
    if deleted or os.environ.get("OPENPROGRAM_POST_EDIT_DIAGNOSTICS", "1").strip() == "0":
        return ""
    findings: list[tuple[int, int, int, str, str]] = list(_check_structural_syntax(file_path, content))

    try:
        from openprogram.host.lsp import get_warm_diagnostics

        raw_diags: list[dict[str, Any]] = get_warm_diagnostics(file_path, wait_s=warm_wait_s)
    except Exception:
        _log.debug("warm LSP diagnostic lookup skipped for %s", file_path, exc_info=True)
        raw_diags = []

    for diag in raw_diags:
        if not isinstance(diag, dict):
            continue
        raw_sev = diag.get("severity")
        sev = int(raw_sev) if isinstance(raw_sev, int) and raw_sev > 0 else 1
        if sev > 2:
            continue
        rng = diag.get("range")
        start = rng.get("start") if isinstance(rng, dict) else None
        line = int(start.get("line", 0)) + 1 if isinstance(start, dict) else 1
        col = int(start.get("character", 0)) + 1 if isinstance(start, dict) else 1
        source = str(diag.get("source") or "lsp").strip() or "lsp"
        msg = " ".join(str(diag.get("message") or "").splitlines()).strip()
        if msg:
            findings.append((sev, max(1, line), max(1, col), source, msg))

    if not findings:
        return ""

    deduped: list[tuple[int, int, int, str, str]] = []
    seen: set[tuple[int, str]] = set()
    for item in sorted(findings, key=lambda x: (x[0], x[1], x[2])):
        key = (item[1], item[4])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)

    limit = max(1, int(max_items))
    shown = deduped[:limit]
    header = f"[Post-edit diagnostics for {Path(file_path).name} ({len(deduped)} issue(s)):]"
    lines = [header]
    for sev, line, col, source, msg in shown:
        label = "error" if sev == 1 else "warning"
        lines.append(f"  line {line}:{col} [{label}] ({source}): {msg}")
    if len(deduped) > limit:
        lines.append(f"  ... and {len(deduped) - limit} more")
    return "\n".join(lines)


def sync_after_file_mutation(
    file_path: str,
    *,
    op: str,
    content: str | None = None,
) -> str:
    """Propagate a file mutation to warm LSP/RepoCodeIndex and return concise inline diagnostics if any."""
    deleted = str(op or "").strip().lower() == "delete"
    synced = 0
    try:
        from openprogram.host.lsp import ensure_server_warming, sync_warm_file

        synced = int(sync_warm_file(file_path, deleted=deleted) or 0)
        if synced == 0 and not deleted and os.environ.get("OPENPROGRAM_POST_EDIT_DIAGNOSTICS", "1").strip() != "0":
            ensure_server_warming(file_path, sync_file=True)
    except Exception:
        _log.debug("post-edit LSP sync skipped for %s", file_path, exc_info=True)
    try:
        from openprogram.state.code_index import notify_repo_file_changed

        notify_repo_file_changed(file_path)
    except Exception:
        _log.debug("post-edit repo index refresh skipped for %s", file_path, exc_info=True)
    try:
        from openprogram.host.backend.mesh import notify_local_workspace_mutated

        notify_local_workspace_mutated(file_path)
    except Exception:
        _log.debug("post-edit mesh workspace sync notify skipped for %s", file_path, exc_info=True)
    return collect_post_edit_diagnostics(
        file_path,
        content=content,
        deleted=deleted,
        warm_wait_s=0.15 if synced > 0 else 0.0,
    )


__all__ = ["collect_post_edit_diagnostics", "sync_after_file_mutation"]
