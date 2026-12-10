"""Automated trajectory failure & low-score clustering for trace-to-eval flywheel."""
from __future__ import annotations

from collections import defaultdict
import hashlib
from typing import Any, Mapping, Sequence


def _failure_signature(trace: Mapping[str, Any]) -> tuple[str, str, str, str]:
    status = str(trace.get("status") or "").strip().lower() or "unknown"
    error_type = str(trace.get("error_type") or "").strip()
    if not error_type:
        meta = trace.get("metadata")
        if isinstance(meta, Mapping):
            error_type = str(meta.get("guardrail_reason") or meta.get("failure_reason") or "").strip()
        if not error_type:
            error_type = "low_eval_score" if status == "completed" else status
    model = str(trace.get("model") or "unknown").strip() or "unknown"
    prompt_ver = str(trace.get("prompt_version") or "unversioned").strip() or "unversioned"

    failed_span = ""
    spans = trace.get("spans")
    if isinstance(spans, Sequence) and not isinstance(spans, (str, bytes)):
        for sp in spans:
            if isinstance(sp, Mapping) and str(sp.get("status") or "").lower() in {"error", "failed"}:
                failed_span = str(sp.get("name") or sp.get("kind") or "")
                break
    return (error_type, model, prompt_ver, failed_span)


def cluster_failed_traces(
    traces: Sequence[Mapping[str, Any]],
    *,
    score_threshold: float = 0.5,
    max_clusters: int = 50,
) -> list[dict[str, Any]]:
    """Group failed or low-scoring execution traces by normalized root-cause signature."""
    grouped: dict[tuple[str, str, str, str], list[Mapping[str, Any]]] = defaultdict(list)
    thresh = float(score_threshold)
    for tr in traces:
        if not isinstance(tr, Mapping):
            continue
        status = str(tr.get("status") or "").strip().lower()
        score = tr.get("eval_score")
        is_low_score = score is not None and float(score) < thresh
        if status not in {"failed", "error", "blocked", "timeout"} and not is_low_score:
            continue
        sig = _failure_signature(tr)
        grouped[sig].append(tr)

    clusters: list[dict[str, Any]] = []
    for sig, items in grouped.items():
        error_type, model, prompt_ver, failed_span = sig
        sig_key = f"{error_type}|{model}|{prompt_ver}|{failed_span}"
        cid = f"clu_{hashlib.sha256(sig_key.encode('utf-8')).hexdigest()[:12]}"
        total_cost = sum(float(item.get("cost_usd") or 0.0) for item in items)
        latencies = [float(item.get("latency_ms") or 0.0) for item in items]
        avg_latency = sum(latencies) / float(len(latencies)) if latencies else 0.0
        sample_ids = [str(item.get("trace_id") or "") for item in items if item.get("trace_id")][:10]
        rec_assertion = (
            {"kind": "no_tool_errors"}
            if failed_span
            else {"kind": "status", "value": "completed"}
        )
        clusters.append({
            "cluster_id": cid,
            "error_type": error_type,
            "model": model,
            "prompt_version": prompt_ver,
            "failed_component": failed_span or None,
            "signature": sig_key,
            "count": len(items),
            "total_cost_usd": round(total_cost, 6),
            "avg_latency_ms": round(avg_latency, 2),
            "sample_trace_ids": sample_ids,
            "recommended_assertion": rec_assertion,
        })

    clusters.sort(key=lambda c: (-int(c["count"]), -float(c["total_cost_usd"]), str(c["cluster_id"])))
    return clusters[: max(1, int(max_clusters))]


__all__ = ["cluster_failed_traces"]
