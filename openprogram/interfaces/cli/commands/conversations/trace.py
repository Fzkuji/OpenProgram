"""``openprogram trace`` — inspect persisted standalone session traces."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import said, tr


def _estimate_model_cost(
    model_ref: str,
    input_tokens: int,
    output_tokens: int,
    cache_read: int,
    cache_create: int,
) -> float:
    """Best-effort USD cost estimate from the model catalog when not stored on the node."""
    if not model_ref or not (input_tokens or output_tokens or cache_read or cache_create):
        return 0.0
    try:
        from openprogram.models.providers.catalog.models import calculate_cost, find_model_ref

        model = find_model_ref(model_ref)
        if model is None or not getattr(model.cost, "is_known", lambda: False)():
            return 0.0
        return float(
            calculate_cost(
                model,
                {
                    "input": input_tokens,
                    "output": output_tokens,
                    "cache_read": cache_read,
                    "cache_write": cache_create,
                },
            )
        )
    except Exception:  # noqa: BLE001 — unknown/offline models degrade to 0.0
        return 0.0


def _extract_node_usage(node: Any) -> dict[str, Any] | None:
    """Normalize token usage and cost fields from a DAG Call node."""
    meta = getattr(node, "metadata", None) or {}
    raw = meta.get("usage")
    has_meta_cost = any(k in meta for k in ("cost_usd", "cost"))
    if not isinstance(raw, dict) and not has_meta_cost:
        return None
    usage_dict = raw if isinstance(raw, dict) else {}

    input_tokens = int(
        usage_dict.get("input_tokens")
        or usage_dict.get("input")
        or usage_dict.get("prompt_tokens")
        or 0
    )
    output_tokens = int(
        usage_dict.get("output_tokens")
        or usage_dict.get("output")
        or usage_dict.get("completion_tokens")
        or 0
    )
    cache_read = int(
        usage_dict.get("cache_read")
        or usage_dict.get("cache_read_tokens")
        or 0
    )
    cache_create = int(
        usage_dict.get("cache_create")
        or usage_dict.get("cache_write")
        or usage_dict.get("cache_write_tokens")
        or 0
    )
    total_tokens = int(usage_dict.get("total_tokens") or 0)
    if total_tokens == 0 and (input_tokens or output_tokens or cache_read or cache_create):
        total_tokens = input_tokens + output_tokens + cache_read + cache_create

    cost_usd: float | None = None
    for candidate in (
        usage_dict.get("cost_usd"),
        usage_dict.get("cost_total"),
        meta.get("cost_usd"),
    ):
        if isinstance(candidate, (int, float)):
            cost_usd = float(candidate)
            break
    if cost_usd is None:
        raw_cost = usage_dict.get("cost") if "cost" in usage_dict else meta.get("cost")
        if isinstance(raw_cost, dict):
            for key in ("total", "total_usd", "cost_total", "cost_usd"):
                if isinstance(raw_cost.get(key), (int, float)):
                    cost_usd = float(raw_cost[key])
                    break
        elif isinstance(raw_cost, (int, float)):
            cost_usd = float(raw_cost)
    if cost_usd is None and getattr(node, "role", "") == "llm":
        cost_usd = _estimate_model_cost(
            getattr(node, "name", "") or "",
            input_tokens,
            output_tokens,
            cache_read,
            cache_create,
        )

    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read": cache_read,
        "cache_create": cache_create,
        "total_tokens": total_tokens,
        "cost_usd": round(float(cost_usd or 0.0), 8),
    }


def _empty_usage_totals() -> dict[str, Any]:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read": 0,
        "cache_create": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
        "llm_calls": 0,
        "code_calls": 0,
        "node_count": 0,
    }


def _add_usage(totals: dict[str, Any], usage: dict[str, Any] | None, *, role: str) -> None:
    totals["node_count"] += 1
    if role == "llm":
        totals["llm_calls"] += 1
    elif role == "code":
        totals["code_calls"] += 1
    if usage is None:
        return
    totals["input_tokens"] += usage["input_tokens"]
    totals["output_tokens"] += usage["output_tokens"]
    totals["cache_read"] += usage["cache_read"]
    totals["cache_create"] += usage["cache_create"]
    totals["total_tokens"] += usage["total_tokens"]
    totals["cost_usd"] = round(totals["cost_usd"] + usage["cost_usd"], 8)


def _build_call_tree(nodes: list[Any]) -> list[tuple[Any, int]]:
    """Order nodes in depth-first call-tree order paired with indentation depth."""
    by_id = {n.id: n for n in nodes}
    children: dict[str, list[Any]] = {}
    roots: list[Any] = []
    for node in nodes:
        caller = getattr(node, "caller", "") or ""
        if caller and caller != "ROOT" and caller in by_id and caller != node.id:
            children.setdefault(caller, []).append(node)
        else:
            roots.append(node)

    ordered: list[tuple[Any, int]] = []
    visited: set[str] = set()

    def visit(node: Any, depth: int) -> None:
        if node.id in visited:
            return
        visited.add(node.id)
        ordered.append((node, depth))
        for child in children.get(node.id, ()):
            visit(child, depth + 1)

    for root in roots:
        visit(root, 0)
    for node in nodes:
        if node.id not in visited:
            visit(node, 0)
    return ordered


def build_trace_report(trace_dir: str | Path, *, session_id: str | None = None) -> dict[str, Any]:
    """Read persisted sessions, DAG call trees, and aggregated usage from ``trace_dir``."""
    from openprogram.state.store import SessionStore

    root = Path(trace_dir).expanduser()
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(tr(f"Trace directory does not exist: {root}", f"trace 目录不存在：{root}"))

    store = SessionStore(root)
    try:
        if session_id is not None:
            row = store.get_session(session_id)
            if row is None:
                raise KeyError(tr(f"Session {session_id!r} not found in {root}", f"{root} 中没有对话 {session_id!r}"))
            selected_rows = [row]
        else:
            selected_rows = store.list_sessions(include_archived=True, limit=10**9)
            if not selected_rows:
                raise ValueError(tr(f"No trace sessions found in {root}", f"{root} 中没有带 trace 的对话"))

        sessions_out: list[dict[str, Any]] = []
        grand_totals = _empty_usage_totals()

        for row in selected_rows:
            sid = row["id"]
            nodes = store.get_nodes(sid)
            tree_pairs = _build_call_tree(nodes)
            session_totals = _empty_usage_totals()
            node_entries: list[dict[str, Any]] = []

            for node, depth in tree_pairs:
                meta = getattr(node, "metadata", None) or {}
                status = meta.get("status") or ("completed" if node.output is not None else "unknown")
                usage = _extract_node_usage(node)
                _add_usage(session_totals, usage, role=node.role)
                node_entries.append({
                    "id": node.id,
                    "seq": node.seq,
                    "role": node.role,
                    "name": node.name,
                    "caller": node.caller or "",
                    "predecessor": node.predecessor,
                    "status": status,
                    "depth": depth,
                    "duration_seconds": meta.get("duration_seconds"),
                    "usage": usage,
                })

            for key in ("input_tokens", "output_tokens", "cache_read", "cache_create",
                        "total_tokens", "llm_calls", "code_calls", "node_count"):
                grand_totals[key] += session_totals[key]
            grand_totals["cost_usd"] = round(grand_totals["cost_usd"] + session_totals["cost_usd"], 8)

            sessions_out.append({
                "session_id": sid,
                "agent_id": row.get("agent_id", ""),
                "source": row.get("source", ""),
                "created_at": row.get("created_at", 0),
                "updated_at": row.get("updated_at", 0),
                "usage": session_totals,
                "nodes": node_entries,
            })

        return {
            "trace_dir": str(root),
            "session_count": len(sessions_out),
            "usage": grand_totals,
            "sessions": sessions_out,
        }
    finally:
        store.close()


def _format_cost(cost_usd: float) -> str:
    return f"${cost_usd:.4f}"


def format_trace_report(report: dict[str, Any]) -> str:
    """Format a trace report into readable terminal output."""
    lines = [
        tr(f"Trace directory: {report['trace_dir']}", f"trace 目录：{report['trace_dir']}"),
        tr(f"Sessions ({report['session_count']}):", f"对话（{report['session_count']}）："),
    ]
    for sess in report["sessions"]:
        u = sess["usage"]
        lines.append(
            f"  - {sess['session_id']}  agent={sess['agent_id'] or '-'}  "
            f"source={sess['source'] or '-'}  nodes={u['node_count']}  "
            f"tokens={u['total_tokens']} (in={u['input_tokens']} out={u['output_tokens']})  "
            f"cost={_format_cost(u['cost_usd'])}"
        )

    for sess in report["sessions"]:
        u = sess["usage"]
        lines.append("")
        lines.append(
            f"{tr('Session', '对话')} {sess['session_id']} "
            f"(nodes={u['node_count']}, llm={u['llm_calls']}, code={u['code_calls']}, "
            f"tokens={u['total_tokens']}, cost={_format_cost(u['cost_usd'])}):"
        )
        if not sess["nodes"]:
            lines.append(tr("  (no DAG nodes)", "  （没有 DAG 节点）"))
            continue
        for node in sess["nodes"]:
            indent = "  " * (node["depth"] + 1)
            parts = [
                f"id={node['id']}",
                f"status={node['status']}",
                f"caller={node['caller'] or '-'}",
            ]
            if node.get("duration_seconds") is not None:
                parts.append(f"{node['duration_seconds']:.3f}s")
            nu = node.get("usage")
            if nu is not None:
                parts.append(
                    f"in={nu['input_tokens']} out={nu['output_tokens']} total={nu['total_tokens']}"
                )
                parts.append(_format_cost(nu["cost_usd"]))
            label = node["name"] or node["role"]
            lines.append(f"{indent}[{node['role']}] {label} ({', '.join(parts)})")

    total = report["usage"]
    lines.append("")
    lines.append(tr(f"Total usage across {report['session_count']} session(s):", f"{report['session_count']} 个对话的总用量："))
    lines.append(
        f"  input_tokens={total['input_tokens']}  output_tokens={total['output_tokens']}  "
        f"cache_read={total['cache_read']}  cache_create={total['cache_create']}  "
        f"total_tokens={total['total_tokens']}  cost_usd={_format_cost(total['cost_usd'])}"
    )
    return "\n".join(lines)


def _cmd_trace_show(
    directory: str,
    *,
    session_id: str | None = None,
    as_json: bool = False,
) -> int:
    """CLI handler for ``openprogram trace show <dir>``."""
    try:
        report = build_trace_report(directory, session_id=session_id)
    except (FileNotFoundError, KeyError, ValueError) as exc:
        print(tr("[error] ", "[错误] ") + said(exc), file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    else:
        print(format_trace_report(report))
    return 0


__all__ = ["_cmd_trace_show", "build_trace_report", "format_trace_report"]
