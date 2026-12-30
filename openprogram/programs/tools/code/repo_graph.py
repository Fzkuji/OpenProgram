"""repo_code_graph — AST symbol, reference, and call-graph tool backed by RepoCodeIndex."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
from pathlib import Path
import re
from typing import Any

from openprogram.host._platform.filesystem import drive_path
from openprogram.programs._host.runtime import ToolReturn, function
from openprogram.programs.tools.code.semble.shared import get_repo_code_index

_LSP_ENRICH_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="op-lsp-cg",
)


def _symbol_char_offset(file_path: Path, line_0: int, sym_name: str) -> int:
    """Resolve UTF-16 column offset of *sym_name* on zero-based *line_0*."""
    short_sym = sym_name.rsplit(".", 1)[-1].strip()
    try:
        with file_path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, raw_line in enumerate(fh):
                if idx != line_0:
                    continue
                if short_sym:
                    m = re.search(rf"\b{re.escape(short_sym)}\b", raw_line)
                    if m is not None:
                        return int(m.start())
                stripped = raw_line.lstrip(" \t")
                return len(raw_line) - len(stripped)
    except OSError:
        return 0
    return 0


def _enrich_call_graph_with_warm_lsp(
    target: Path,
    idx: Any,
    symbol: str,
    ast_graph: dict[str, Any],
    *,
    timeout_s: float = 1.5,
) -> dict[str, Any]:
    """Enrich an AST call graph with incoming/outgoing edges from an already-warm LSP server."""
    sym_name = str(symbol or "").strip()
    if not sym_name:
        return ast_graph
    try:
        from openprogram.host.lsp import client as lsp_client

        candidates = idx.search_symbols(sym_name, limit=5) or []
        chosen = next(
            (c for c in candidates if c.get("qualname") == sym_name or c.get("name") == sym_name),
            candidates[0] if candidates else None,
        )
        if not chosen or not chosen.get("relpath"):
            return ast_graph
        resolved_root = target.resolve()
        file_path = (resolved_root / str(chosen["relpath"])).resolve()
        if not file_path.is_relative_to(resolved_root) or not file_path.is_file():
            return ast_graph
        spec = lsp_client.spec_for_file(str(file_path))
        if spec is None:
            return ast_graph
        workspace = lsp_client.find_workspace(str(file_path), language_id=spec.language_id)
        key = (spec.language_id, workspace)
        lock = getattr(lsp_client, "_servers_lock", None)
        servers = getattr(lsp_client, "_servers", {})
        server = None
        if lock is not None:
            with lock:
                cand = servers.get(key)
                if cand is not None and cand.process.poll() is None:
                    server = cand
        if server is None:
            return ast_graph

        uri = lsp_client.path_to_uri(str(file_path))
        line_0 = max(0, int(chosen.get("line") or 1) - 1)
        pos = {"line": line_0, "character": _symbol_char_offset(file_path, line_0, sym_name)}

        def _query() -> list[dict[str, Any]]:
            server.open_file(str(file_path))
            edges: list[dict[str, Any]] = []
            for direction in ("incoming", "outgoing"):
                rows = server.call_hierarchy(uri, pos, direction=direction, timeout=max(0.2, float(timeout_s)))
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    peer_item = row.get("from" if direction == "incoming" else "to")
                    if not isinstance(peer_item, dict):
                        continue
                    peer_name = str(peer_item.get("name") or "").strip()
                    peer_uri = str(peer_item.get("uri") or "")
                    if not peer_name or not peer_uri:
                        continue
                    try:
                        peer_abs = Path(lsp_client.uri_to_path(peer_uri)).resolve()
                        if not peer_abs.is_relative_to(resolved_root):
                            continue
                        peer_rel = peer_abs.relative_to(resolved_root).as_posix()
                    except Exception:
                        continue
                    sel_rng = peer_item.get("selectionRange") or peer_item.get("range") or {}
                    start = sel_rng.get("start") if isinstance(sel_rng, dict) else {}
                    edge_line = int(start.get("line", 0)) + 1 if isinstance(start, dict) else 1
                    edges.append({
                        "caller": peer_name if direction == "incoming" else sym_name,
                        "callee": sym_name if direction == "incoming" else peer_name,
                        "relpath": peer_rel,
                        "line": edge_line,
                    })
            return edges

        fut = _LSP_ENRICH_POOL.submit(_query)
        lsp_edges = fut.result(timeout=max(0.2, float(timeout_s)))
        if not lsp_edges:
            return ast_graph
        return idx.merge_lsp_call_edges(ast_graph, lsp_edges)
    except Exception:
        return ast_graph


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
    target = Path(drive_path(root)).resolve() if root else (base if base is not None else Path(os.getcwd()).resolve())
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
    cg = _enrich_call_graph_with_warm_lsp(target, idx, query, cg)
    return {"action": act, **cg}


@function(
    name="repo_code_graph",
    description=(
        "Query the incremental AST symbol table, import map, call graph, semantic code search, and PageRank repo map "
        "(actions: search_symbols, hybrid_search, semantic_search, find_references, call_graph, impact_analysis, refresh, repo_map)."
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
