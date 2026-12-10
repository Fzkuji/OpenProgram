"""repo_code_graph — AST symbol, reference, and call-graph tool backed by RepoCodeIndex."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from openprogram.programs._host.runtime import ToolReturn, function
from openprogram.programs.tools.code.semble.shared import get_repo_code_index


def _resolve_allowed_root() -> Path | None:
    try:
        from openprogram.host import runtime_facts

        sid = runtime_facts.current_session_id()
        if sid:
            wd = runtime_facts.session_workdir(sid)
            if wd:
                return Path(wd).resolve()
    except Exception:
        return None
    return None


def _repo_code_graph_impl(
    action: str,
    query: str = "",
    *,
    root: str | None = None,
    kind: str | None = None,
    depth: int = 2,
    limit: int = 50,
    changed_files: list[str] | tuple[str, ...] | None = None,
    allowed_root: str | Path | None = None,
) -> dict[str, Any]:
    act = str(action or "").strip().lower()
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
        raise ValueError(
            "action must be one of: search_symbols, hybrid_search, semantic_search, "
            "find_references, call_graph, impact_analysis, refresh, repo_map"
        )
    if isinstance(root, str) and root.strip().startswith("mesh://"):
        from openprogram.programs.tools.files._remote import _mesh_backend

        backend, mtarget, _canon = _mesh_backend(root)
        return backend.code_graph(
            act,
            query,
            rel_path=mtarget.rel_path,
            kind=kind,
            depth=depth,
            limit=limit,
            changed_files=list(changed_files) if changed_files is not None else None,
        )
    boundary = allowed_root if allowed_root is not None else _resolve_allowed_root()
    base = Path(boundary).resolve() if boundary is not None else None
    target = Path(root).resolve() if root else (base if base is not None else Path(os.getcwd()).resolve())
    if base is not None and not target.is_relative_to(base):
        raise ValueError(f"root {str(target)!r} escapes allowed workspace {str(base)!r}")
    if not target.is_dir():
        raise ValueError(f"repository directory does not exist: {str(target)!r}")

    idx = get_repo_code_index(target, refresh=(act != "refresh"))
    if act == "refresh":
        stats = idx.refresh()
        return {"action": act, "root": str(target), **stats}
    if act == "repo_map":
        rendered = idx.render_repo_map(max_tokens=max(200, min(4000, int(limit or 50) * 40)))
        return {"action": act, "root": str(target), "repo_map": rendered}
    if act == "search_symbols":
        matches = idx.search_symbols(query, kind=kind, limit=limit)
        return {"action": act, "query": query, "count": len(matches), "symbols": matches}
    if act == "hybrid_search":
        matches = idx.hybrid_search(query, kind=kind, limit=limit)
        return {"action": act, "query": query, "count": len(matches), "symbols": matches}
    if act == "semantic_search":
        matches = idx.semantic_search(query, kind=kind, limit=limit)
        return {"action": act, "query": query, "count": len(matches), "symbols": matches}
    if act == "find_references":
        refs = idx.find_references(query, limit=limit)
        return {"action": act, "symbol": query, "count": len(refs), "references": refs}
    if act == "impact_analysis":
        files = list(changed_files) if changed_files is not None else [s.strip() for s in str(query or "").split(",") if s.strip()]
        imp = idx.impact_analysis(files, depth=depth, max_impacted=limit)
        return {"action": act, **imp}
    cg = idx.call_graph(query, depth=depth)
    return {"action": act, **cg}


@function(
    name="repo_code_graph",
    description=(
        "Query the incremental AST symbol table, import map, call graph, and semantic code search for a repository "
        "(actions: search_symbols, hybrid_search, semantic_search, find_references, call_graph, impact_analysis, refresh)."
    ),
    toolset=["core"],
    path_params={"root": "read"},
)
async def repo_code_graph(
    action: str,
    query: str = "",
    root: str | None = None,
    kind: str | None = None,
    depth: int = 2,
    limit: int = 50,
    changed_files: list[str] | None = None,
) -> ToolReturn:
    """Query incremental AST symbols, references, call graph, or change impact for a codebase."""
    try:
        res = await asyncio.to_thread(
            _repo_code_graph_impl,
            action,
            query,
            root=root,
            kind=kind,
            depth=depth,
            limit=limit,
            changed_files=changed_files,
        )
        return ToolReturn(
            text=json.dumps(res, ensure_ascii=False, indent=2, default=str),
            is_error=False,
            json_data=res,
        )
    except (ValueError, PermissionError, FileNotFoundError, ConnectionError, RuntimeError) as exc:
        return ToolReturn(text=f"Error: {exc}", is_error=True)


__all__ = ["_repo_code_graph_impl", "repo_code_graph"]
