"""Best-effort post-edit warm LSP, repo index synchronization, and instant syntax/LSP diagnostics."""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from openprogram.runtime.verification.gates import (
    _BRACE_CODE_EXTS,
    _check_balanced_delimiters,
    _format_related_info_suffix,
    _post_edit_lsp_wait_s,
    check_structural_syntax as _check_structural_syntax,
    inline_post_edit_diagnostics_deferred,
)

_log = logging.getLogger(__name__)


def collect_post_edit_diagnostics(
    file_path: str,
    *,
    content: str | None = None,
    deleted: bool = False,
    warm_wait_s: float | None = None,
    max_items: int = 8,
) -> str:
    """Collect zero-latency structural syntax errors + already-warm LSP diagnostics for edited files."""
    if deleted or os.environ.get("OPENPROGRAM_POST_EDIT_DIAGNOSTICS", "1").strip() == "0":
        return ""
    findings: list[tuple[int, int, int, str, str]] = list(_check_structural_syntax(file_path, content))
    eff_wait_s = _post_edit_lsp_wait_s() if warm_wait_s is None else max(0.0, float(warm_wait_s))

    try:
        from openprogram.host.lsp import get_warm_diagnostics

        raw_diags: list[dict[str, Any]] = get_warm_diagnostics(file_path, wait_s=eff_wait_s)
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
            msg = f"{msg}{_format_related_info_suffix(diag)}"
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
    """Propagate a file mutation to warm LSP/RepoCodeIndex and return inline diagnostics when standalone."""
    deleted = str(op or "").strip().lower() == "delete"
    synced = 0
    try:
        from openprogram.host.lsp import ensure_server_warming, sync_warm_file

        synced = int(sync_warm_file(file_path, deleted=deleted) or 0)
        if synced == 0 and not deleted and os.environ.get("OPENPROGRAM_POST_EDIT_DIAGNOSTICS", "1").strip() != "0":
            ensure_server_warming(file_path, sync_file=True, auto=True)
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
    if inline_post_edit_diagnostics_deferred():
        return ""
    return collect_post_edit_diagnostics(
        file_path,
        content=content,
        deleted=deleted,
        warm_wait_s=_post_edit_lsp_wait_s() if synced > 0 else 0.0,
    )


__all__ = [
    "_BRACE_CODE_EXTS",
    "_check_balanced_delimiters",
    "_check_structural_syntax",
    "collect_post_edit_diagnostics",
    "sync_after_file_mutation",
]
