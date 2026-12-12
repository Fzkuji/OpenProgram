"""Native WAL SQLite trace analytics store and prompt version A/B registry."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any, Mapping
import math
from pathlib import Path
import threading
import time
import uuid

from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store
from openprogram.state.secrets.removal import remove_secret_values, remove_secrets
from openprogram.state.paths import get_state_dir
from openprogram.state.trace_context import current_trace_context

_TRACE_ANALYTICS_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create prompt_versions, traces, and trace_spans tables",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS prompt_versions ("
            "prompt_hash TEXT PRIMARY KEY, "
            "name TEXT NOT NULL, "
            "version TEXT NOT NULL, "
            "workspace_id TEXT NOT NULL DEFAULT 'default', "
            "template_preview TEXT NOT NULL DEFAULT '', "
            "metadata_json TEXT NOT NULL DEFAULT '{}', "
            "created_at REAL NOT NULL);"
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_prompt_versions_name_ver_ws ON prompt_versions(name, version, workspace_id);"
            "CREATE TABLE IF NOT EXISTS traces ("
            "trace_id TEXT PRIMARY KEY, "
            "execution_id TEXT, "
            "session_id TEXT, "
            "workspace_id TEXT NOT NULL DEFAULT 'default', "
            "tenant_id TEXT, "
            "model TEXT, "
            "provider TEXT, "
            "prompt_version TEXT, "
            "prompt_hash TEXT, "
            "status TEXT NOT NULL DEFAULT 'completed', "
            "ttft_ms REAL, "
            "latency_ms REAL, "
            "input_tokens INTEGER NOT NULL DEFAULT 0, "
            "output_tokens INTEGER NOT NULL DEFAULT 0, "
            "cache_read_tokens INTEGER NOT NULL DEFAULT 0, "
            "cache_write_tokens INTEGER NOT NULL DEFAULT 0, "
            "cache_hit_rate REAL NOT NULL DEFAULT 0.0, "
            "cost_usd REAL NOT NULL DEFAULT 0.0, "
            "tool_calls INTEGER NOT NULL DEFAULT 0, "
            "eval_score REAL, "
            "error_type TEXT, "
            "created_at REAL NOT NULL, "
            "metadata_json TEXT NOT NULL DEFAULT '{}');"
            "CREATE INDEX IF NOT EXISTS idx_traces_ws_created ON traces(workspace_id, created_at DESC);"
            "CREATE INDEX IF NOT EXISTS idx_traces_model_created ON traces(model, created_at DESC);"
            "CREATE INDEX IF NOT EXISTS idx_traces_prompt_hash ON traces(prompt_hash);"
            "CREATE INDEX IF NOT EXISTS idx_traces_prompt_version ON traces(prompt_version);"
            "CREATE TABLE IF NOT EXISTS trace_spans ("
            "span_id TEXT PRIMARY KEY, "
            "trace_id TEXT NOT NULL, "
            "parent_span_id TEXT, "
            "name TEXT NOT NULL, "
            "kind TEXT NOT NULL, "
            "status TEXT NOT NULL, "
            "started_at REAL NOT NULL, "
            "duration_ms REAL NOT NULL, "
            "attributes_json TEXT NOT NULL DEFAULT '{}');"
            "CREATE INDEX IF NOT EXISTS idx_trace_spans_trace ON trace_spans(trace_id, started_at ASC);"
        ),
    ),
    SchemaMigration(
        version=2,
        description="create trace_feedback table for human-in-the-loop scoring and eval promotion",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS trace_feedback ("
            "feedback_id TEXT PRIMARY KEY, "
            "trace_id TEXT NOT NULL, "
            "workspace_id TEXT NOT NULL DEFAULT 'default', "
            "actor_id TEXT, "
            "rating TEXT NOT NULL, "
            "score REAL, "
            "comment TEXT NOT NULL DEFAULT '', "
            "tags_json TEXT NOT NULL DEFAULT '[]', "
            "created_at REAL NOT NULL);"
            "CREATE INDEX IF NOT EXISTS idx_trace_feedback_trace ON trace_feedback(trace_id, created_at DESC);"
            "CREATE INDEX IF NOT EXISTS idx_trace_feedback_ws ON trace_feedback(workspace_id, created_at DESC);"
        ),
    ),
)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * max(0.0, min(1.0, pct))
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return float(ordered[int(idx)])
    frac = idx - lo
    return float(ordered[lo] * (1.0 - frac) + ordered[hi] * frac)


def _redact_preview(template: str, *, limit: int = 512) -> str:
    cleaned = remove_secrets(remove_secret_values(str(template or "")))
    if len(cleaned) > limit:
        return cleaned[:limit] + "…"
    return cleaned


class TraceAnalyticsStore:
    """Durable SQLite / PostgreSQL analytics store correlating traces, spans, models, cost, and prompt versions."""

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        store: RelationalStore | None = None,
    ) -> None:
        self._db_path = (
            Path(db_path)
            if db_path is not None
            else (get_state_dir() / "telemetry" / "trace_analytics.db")
        )
        self._lock = threading.RLock()
        self._store = store or open_relational_store("trace_analytics", self._db_path)
        self._store.apply_migrations("trace_analytics", _TRACE_ANALYTICS_MIGRATIONS)

    def close(self) -> None:
        with self._lock:
            self._store.close()

    # ------------------------------------------------------------------
    # Prompt versioning
    # ------------------------------------------------------------------

    @staticmethod
    def _prompt_row(row: Any | None) -> dict[str, Any] | None:
        if row is None:
            return None
        try:
            meta = json.loads(row["metadata_json"] or "{}")
        except json.JSONDecodeError:
            meta = {}
        return {
            "prompt_hash": row["prompt_hash"],
            "name": row["name"],
            "version": row["version"],
            "workspace_id": row["workspace_id"],
            "template_preview": row["template_preview"],
            "metadata": meta if isinstance(meta, dict) else {},
            "created_at": float(row["created_at"]),
        }

    def register_prompt(
        self,
        name: str,
        version: str,
        template: str,
        *,
        workspace_id: str = "default",
        metadata: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        norm_name = str(name or "").strip()
        norm_ver = str(version or "").strip()
        if not norm_name or not norm_ver:
            raise ValueError("name and version are required")
        prompt_hash = hashlib.sha256(str(template or "").encode("utf-8")).hexdigest()[:16]
        preview = _redact_preview(str(template or ""))
        ws = str(workspace_id or "default")
        ts = time.time() if now is None else float(now)
        meta_json = json.dumps(dict(metadata or {}), ensure_ascii=False, default=str)
        with self._lock:
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO prompt_versions (
                        prompt_hash, name, version, workspace_id, template_preview, metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(prompt_hash) DO UPDATE SET
                        name = excluded.name,
                        version = excluded.version,
                        workspace_id = excluded.workspace_id,
                        template_preview = excluded.template_preview,
                        metadata_json = excluded.metadata_json
                    """,
                    (prompt_hash, norm_name, norm_ver, ws, preview, meta_json, ts),
                )
                row = self._store.fetchone(
                    "SELECT * FROM prompt_versions WHERE prompt_hash = ?", (prompt_hash,)
                )
            return self._prompt_row(row)  # type: ignore[return-value]

    def list_prompts(
        self,
        *,
        name: str | None = None,
        workspace_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if name:
            clauses.append("name = ?")
            params.append(str(name))
        if workspace_id:
            clauses.append("workspace_id = ?")
            params.append(str(workspace_id))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(1000, int(limit))))
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM prompt_versions {where} ORDER BY created_at DESC LIMIT ?",
                tuple(params),
            )
            return [self._prompt_row(r) for r in rows if r is not None]  # type: ignore[misc]

    def get_prompt(self, identifier: str) -> dict[str, Any] | None:
        ident = str(identifier or "").strip()
        if not ident:
            return None
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM prompt_versions WHERE prompt_hash = ? OR version = ? ORDER BY created_at DESC LIMIT 1",
                (ident, ident),
            )
            return self._prompt_row(row)

    # ------------------------------------------------------------------
    # Traces & Spans
    # ------------------------------------------------------------------

    @staticmethod
    def _trace_row(row: Any | None) -> dict[str, Any] | None:
        if row is None:
            return None
        try:
            meta = json.loads(row["metadata_json"] or "{}")
        except json.JSONDecodeError:
            meta = {}
        return {
            "trace_id": row["trace_id"],
            "execution_id": row["execution_id"],
            "session_id": row["session_id"],
            "workspace_id": row["workspace_id"],
            "tenant_id": row["tenant_id"],
            "model": row["model"],
            "provider": row["provider"],
            "prompt_version": row["prompt_version"],
            "prompt_hash": row["prompt_hash"],
            "status": row["status"],
            "ttft_ms": float(row["ttft_ms"]) if row["ttft_ms"] is not None else None,
            "latency_ms": float(row["latency_ms"]) if row["latency_ms"] is not None else None,
            "input_tokens": int(row["input_tokens"]),
            "output_tokens": int(row["output_tokens"]),
            "cache_read_tokens": int(row["cache_read_tokens"]),
            "cache_write_tokens": int(row["cache_write_tokens"]),
            "cache_hit_rate": float(row["cache_hit_rate"]),
            "cost_usd": float(row["cost_usd"]),
            "tool_calls": int(row["tool_calls"]),
            "eval_score": float(row["eval_score"]) if row["eval_score"] is not None else None,
            "error_type": row["error_type"],
            "created_at": float(row["created_at"]),
            "metadata": meta if isinstance(meta, dict) else {},
        }

    def record_trace(
        self,
        *,
        trace_id: str | None = None,
        execution_id: str | None = None,
        session_id: str | None = None,
        workspace_id: str | None = None,
        tenant_id: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        prompt_version: str | None = None,
        prompt_hash: str | None = None,
        status: str = "completed",
        ttft_ms: float | None = None,
        latency_ms: float | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        cache_hit_rate: float | None = None,
        cost_usd: float = 0.0,
        tool_calls: int = 0,
        eval_score: float | None = None,
        error_type: str | None = None,
        created_at: float | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        ctx = current_trace_context()
        resolved_trace_id = str(trace_id or ctx.get("trace_id") or f"tr_{uuid.uuid4().hex[:24]}")
        resolved_ws = str(workspace_id or ctx.get("workspace_id") or "default")
        resolved_tenant = tenant_id or (ctx.get("tenant_id") if isinstance(ctx.get("tenant_id"), str) else None)
        inp = max(0, int(input_tokens))
        out = max(0, int(output_tokens))
        cread = max(0, int(cache_read_tokens))
        cwrite = max(0, int(cache_write_tokens))
        if cache_hit_rate is None:
            denom = inp + cread
            hit = round(cread / denom, 6) if denom > 0 else 0.0
        else:
            hit = max(0.0, min(1.0, float(cache_hit_rate)))
        ts = time.time() if created_at is None else float(created_at)
        meta_json = json.dumps(dict(metadata or {}), ensure_ascii=False, default=str)
        with self._lock:
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO traces (
                        trace_id, execution_id, session_id, workspace_id, tenant_id,
                        model, provider, prompt_version, prompt_hash, status,
                        ttft_ms, latency_ms, input_tokens, output_tokens,
                        cache_read_tokens, cache_write_tokens, cache_hit_rate,
                        cost_usd, tool_calls, eval_score, error_type, created_at, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(trace_id) DO UPDATE SET
                        execution_id = COALESCE(excluded.execution_id, traces.execution_id),
                        session_id = COALESCE(excluded.session_id, traces.session_id),
                        model = COALESCE(excluded.model, traces.model),
                        provider = COALESCE(excluded.provider, traces.provider),
                        prompt_version = COALESCE(excluded.prompt_version, traces.prompt_version),
                        prompt_hash = COALESCE(excluded.prompt_hash, traces.prompt_hash),
                        status = excluded.status,
                        ttft_ms = COALESCE(excluded.ttft_ms, traces.ttft_ms),
                        latency_ms = COALESCE(excluded.latency_ms, traces.latency_ms),
                        input_tokens = excluded.input_tokens,
                        output_tokens = excluded.output_tokens,
                        cache_read_tokens = excluded.cache_read_tokens,
                        cache_write_tokens = excluded.cache_write_tokens,
                        cache_hit_rate = excluded.cache_hit_rate,
                        cost_usd = excluded.cost_usd,
                        tool_calls = excluded.tool_calls,
                        eval_score = COALESCE(excluded.eval_score, traces.eval_score),
                        error_type = excluded.error_type
                    """,
                    (
                        resolved_trace_id,
                        execution_id,
                        session_id,
                        resolved_ws,
                        resolved_tenant,
                        model,
                        provider,
                        prompt_version,
                        prompt_hash,
                        str(status or "completed"),
                        float(ttft_ms) if ttft_ms is not None else None,
                        float(latency_ms) if latency_ms is not None else None,
                        inp,
                        out,
                        cread,
                        cwrite,
                        hit,
                        float(cost_usd),
                        max(0, int(tool_calls)),
                        float(eval_score) if eval_score is not None else None,
                        error_type,
                        ts,
                        meta_json,
                    ),
                )
                row = self._store.fetchone(
                    "SELECT * FROM traces WHERE trace_id = ?", (resolved_trace_id,)
                )
            return self._trace_row(row)  # type: ignore[return-value]

    def record_span(
        self,
        trace_id: str,
        *,
        span_id: str | None = None,
        parent_span_id: str | None = None,
        name: str,
        kind: str = "tool",
        status: str = "ok",
        started_at: float | None = None,
        duration_ms: float = 0.0,
        attributes: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        sid = str(span_id or f"sp_{uuid.uuid4().hex[:16]}")
        ts = time.time() if started_at is None else float(started_at)
        dur = max(0.0, float(duration_ms))
        attrs_json = json.dumps(dict(attributes or {}), ensure_ascii=False, default=str)
        with self._lock:
            self._store.execute(
                """
                INSERT INTO trace_spans (
                    span_id, trace_id, parent_span_id, name, kind, status,
                    started_at, duration_ms, attributes_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(span_id) DO UPDATE SET
                    status = excluded.status,
                    duration_ms = excluded.duration_ms,
                    attributes_json = excluded.attributes_json
                """,
                (sid, str(trace_id), parent_span_id, str(name), str(kind), str(status), ts, dur, attrs_json),
            )
        return {
            "span_id": sid,
            "trace_id": str(trace_id),
            "parent_span_id": parent_span_id,
            "name": str(name),
            "kind": str(kind),
            "status": str(status),
            "started_at": ts,
            "duration_ms": dur,
            "attributes": dict(attributes or {}),
        }

    def attach_eval_score(self, trace_id: str, score: float) -> bool:
        with self._lock:
            cur = self._store.execute(
                "UPDATE traces SET eval_score = ? WHERE trace_id = ?",
                (float(score), str(trace_id)),
            )
            return cur.rowcount > 0

    def get_trace(self, trace_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM traces WHERE trace_id = ?", (str(trace_id),)
            )
            if row is None:
                return None
            trace = self._trace_row(row)
            assert trace is not None
            spans = self._store.fetchall(
                "SELECT * FROM trace_spans WHERE trace_id = ? ORDER BY started_at ASC",
                (str(trace_id),),
            )
            trace["spans"] = [
                {
                    "span_id": s["span_id"],
                    "trace_id": s["trace_id"],
                    "parent_span_id": s["parent_span_id"],
                    "name": s["name"],
                    "kind": s["kind"],
                    "status": s["status"],
                    "started_at": float(s["started_at"]),
                    "duration_ms": float(s["duration_ms"]),
                    "attributes": json.loads(s["attributes_json"] or "{}"),
                }
                for s in spans
            ]
            return trace

    def get_trace_tree(self, trace_id: str) -> dict[str, Any] | None:
        """Return a trace with a cycle-safe hierarchical span tree and human feedback."""
        trace = self.get_trace(trace_id)
        if trace is None:
            return None
        spans = list(trace.get("spans") or [])
        nodes: dict[str, dict[str, Any]] = {
            str(sp["span_id"]): {**sp, "children": []}
            for sp in spans
        }
        # Synthesize virtual turn root span(s) when children reference sp_turn_*
        # without duplicating rows in get_trace()["spans"].
        for sp in spans:
            pid = sp.get("parent_span_id")
            if isinstance(pid, str) and pid.startswith("sp_turn_") and pid not in nodes:
                nodes[pid] = {
                    "span_id": pid,
                    "trace_id": str(trace_id),
                    "parent_span_id": None,
                    "name": "turn",
                    "kind": "turn",
                    "status": str(trace.get("status") or "completed"),
                    "started_at": float(trace.get("created_at") or sp.get("started_at") or 0.0),
                    "duration_ms": float(trace.get("latency_ms") or 0.0),
                    "attributes": {"virtual": True},
                    "children": [],
                }
        ordered_items = list(nodes.values())
        parents: dict[str, str | None] = {}
        for sp in ordered_items:
            sid = str(sp["span_id"])
            pid = sp.get("parent_span_id")
            pid_str = str(pid) if pid else None
            if pid_str == sid or (pid_str is not None and pid_str not in nodes):
                pid_str = None
            parents[sid] = pid_str

        # Break any cycles before attaching children
        for sid in list(parents):
            seen = {sid}
            cur = parents[sid]
            while cur is not None:
                if cur in seen:
                    parents[sid] = None
                    break
                seen.add(cur)
                cur = parents.get(cur)

        roots: list[dict[str, Any]] = []
        for sp in ordered_items:
            sid = str(sp["span_id"])
            node = nodes[sid]
            pid_str = parents.get(sid)
            if pid_str is not None and pid_str in nodes:
                nodes[pid_str]["children"].append(node)
            else:
                roots.append(node)

        max_depth = 0
        stack: list[tuple[dict[str, Any], int]] = [(r, 1) for r in roots]
        while stack:
            cur_node, depth = stack.pop()
            if depth > max_depth:
                max_depth = depth
            for child in cur_node["children"]:
                stack.append((child, depth + 1))

        return {
            **trace,
            "tree": roots,
            "span_count": len(spans),
            "max_depth": max_depth,
            "feedback": self.list_feedback(trace_id),
        }

    def add_feedback(
        self,
        trace_id: str,
        *,
        rating: str,
        score: float | None = None,
        comment: str = "",
        tags: Sequence[str] | None = None,
        actor_id: str | None = None,
        workspace_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Record human feedback on a trace and update its rolling ``eval_score``."""
        clean_rating = str(rating or "").strip().lower()
        if clean_rating not in {"thumbs_up", "thumbs_down", "flag", "score"}:
            raise ValueError(f"unsupported feedback rating: {rating!r}")
        if score is not None:
            eff_score: float | None = float(score)
            if not math.isfinite(eff_score) or eff_score < 0.0 or eff_score > 1.0:
                raise ValueError("feedback score must be a finite number between 0.0 and 1.0")
        elif clean_rating == "thumbs_up":
            eff_score = 1.0
        elif clean_rating == "thumbs_down":
            eff_score = 0.0
        else:
            eff_score = None

        trace = self.get_trace(trace_id)
        if trace is None:
            raise KeyError(f"trace not found: {trace_id}")
        trace_ws = str(trace.get("workspace_id") or "default")
        if workspace_id is not None and trace_ws != workspace_id:
            raise PermissionError(f"trace {trace_id!r} belongs to another workspace")

        fid = f"fb_{uuid.uuid4().hex[:16]}"
        ts = time.time() if now is None else float(now)
        clean_tags = [str(t).strip() for t in (tags or ()) if str(t).strip()]
        tags_json = json.dumps(clean_tags, ensure_ascii=False)
        clean_comment = _redact_preview(str(comment or ""), limit=2000)

        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO trace_feedback (
                    feedback_id, trace_id, workspace_id, actor_id,
                    rating, score, comment, tags_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fid,
                    str(trace_id),
                    trace_ws,
                    str(actor_id) if actor_id else None,
                    clean_rating,
                    eff_score,
                    clean_comment,
                    tags_json,
                    ts,
                ),
            )
            if eff_score is not None:
                avg_row = self._store.fetchone(
                    "SELECT AVG(score) AS avg_score FROM trace_feedback WHERE trace_id = ? AND score IS NOT NULL",
                    (str(trace_id),),
                )
                if avg_row is not None and avg_row["avg_score"] is not None:
                    self._store.execute(
                        "UPDATE traces SET eval_score = ? WHERE trace_id = ?",
                        (round(float(avg_row["avg_score"]), 4), str(trace_id)),
                    )
        return {
            "feedback_id": fid,
            "trace_id": str(trace_id),
            "workspace_id": trace_ws,
            "actor_id": str(actor_id) if actor_id else None,
            "rating": clean_rating,
            "score": eff_score,
            "comment": clean_comment,
            "tags": clean_tags,
            "created_at": ts,
        }

    def list_feedback(self, trace_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        lim = max(1, min(500, int(limit)))
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM trace_feedback WHERE trace_id = ? ORDER BY created_at DESC LIMIT ?",
                (str(trace_id), lim),
            )
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                parsed_tags = json.loads(str(r["tags_json"] or "[]"))
            except ValueError:
                parsed_tags = []
            out.append({
                "feedback_id": str(r["feedback_id"]),
                "trace_id": str(r["trace_id"]),
                "workspace_id": str(r["workspace_id"]),
                "actor_id": str(r["actor_id"]) if r["actor_id"] is not None else None,
                "rating": str(r["rating"]),
                "score": float(r["score"]) if r["score"] is not None else None,
                "comment": str(r["comment"] or ""),
                "tags": parsed_tags if isinstance(parsed_tags, list) else [],
                "created_at": float(r["created_at"]),
            })
        return out

    def promote_trace_to_eval_case(
        self,
        trace_id: str,
        *,
        suite_id: str | None = None,
        suite_name: str | None = None,
        assertions: Sequence[Mapping[str, Any]] | None = None,
        description: str = "",
        eval_store: Any | None = None,
    ) -> dict[str, Any]:
        """Promote a trace into a reusable :class:`EvalCase` in :class:`EvalStore`."""
        from openprogram.runtime.evals.models import EvalAssertion, EvalCase
        from openprogram.runtime.evals.store import get_eval_store

        trace = self.get_trace(trace_id)
        if trace is None:
            raise KeyError(f"trace not found: {trace_id}")

        parsed_assertions = tuple(
            EvalAssertion(
                kind=str(a.get("kind") or "status"),
                value=a.get("value"),
                weight=float(a.get("weight", 1.0)),
            )
            for a in (assertions or ({"kind": "status", "value": trace.get("status") or "completed"},))
        )
        case = EvalCase(
            case_id=f"case_{trace_id}_{uuid.uuid4().hex[:6]}",
            execution_id=str(trace.get("execution_id") or trace_id),
            assertions=parsed_assertions,
            description=str(description or f"Promoted from trace {trace_id}"),
        )

        trace_ws = str(trace.get("workspace_id") or "default")
        store = eval_store or get_eval_store()
        if suite_id and (existing := store.get_suite(suite_id)) is not None:
            if str(getattr(existing, "workspace_id", "default")) != trace_ws:
                raise PermissionError(f"eval suite {suite_id!r} belongs to another workspace")
            suite = store.update_suite(suite_id, [*existing.cases, case])
        else:
            target_name = str(suite_name or f"Promoted Trace Evals ({trace_ws})").strip()
            suite = store.create_suite(
                target_name,
                [case],
                description=f"Promoted from trace analytics ({trace_id})",
                suite_id=suite_id,
                workspace_id=trace_ws,
            )

        with self._lock, self._store.transaction():
            meta = dict(trace.get("metadata") or {})
            meta["promoted_eval_suite_id"] = suite.suite_id
            meta["promoted_eval_case_id"] = case.case_id
            self._store.execute(
                "UPDATE traces SET metadata_json = ? WHERE trace_id = ?",
                (json.dumps(meta, ensure_ascii=False, default=str), str(trace_id)),
            )

        return {
            "trace_id": str(trace_id),
            "suite_id": suite.suite_id,
            "suite_version": int(suite.version),
            "case_id": case.case_id,
        }

    @staticmethod
    def _summarize(traces: list[dict[str, Any]]) -> dict[str, Any]:
        count = len(traces)
        if count == 0:
            return {
                "count": 0,
                "completed": 0,
                "failed": 0,
                "error_rate": 0.0,
                "avg_latency_ms": 0.0,
                "p95_latency_ms": 0.0,
                "avg_ttft_ms": 0.0,
                "total_cost_usd": 0.0,
                "avg_cost_usd": 0.0,
                "avg_cache_hit_rate": 0.0,
                "avg_eval_score": None,
            }
        failed = sum(1 for t in traces if t["status"] == "failed")
        completed = count - failed
        latencies = [float(t["latency_ms"]) for t in traces if t["latency_ms"] is not None]
        ttfts = [float(t["ttft_ms"]) for t in traces if t["ttft_ms"] is not None]
        costs = [float(t["cost_usd"]) for t in traces]
        hits = [float(t["cache_hit_rate"]) for t in traces]
        scores = [float(t["eval_score"]) for t in traces if t["eval_score"] is not None]
        total_cost = sum(costs)
        return {
            "count": count,
            "completed": completed,
            "failed": failed,
            "error_rate": round(failed / count, 4),
            "avg_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
            "p95_latency_ms": round(_percentile(latencies, 0.95), 2) if latencies else 0.0,
            "avg_ttft_ms": round(sum(ttfts) / len(ttfts), 2) if ttfts else 0.0,
            "total_cost_usd": round(total_cost, 6),
            "avg_cost_usd": round(total_cost / count, 6),
            "avg_cache_hit_rate": round(sum(hits) / count, 4),
            "avg_eval_score": round(sum(scores) / len(scores), 4) if scores else None,
        }

    def query_traces(
        self,
        *,
        workspace_id: str | None = None,
        model: str | None = None,
        prompt_version: str | None = None,
        prompt_hash: str | None = None,
        status: str | None = None,
        since: float | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id:
            clauses.append("workspace_id = ?")
            params.append(str(workspace_id))
        if model:
            clauses.append("model = ?")
            params.append(str(model))
        if prompt_version:
            clauses.append("prompt_version = ?")
            params.append(str(prompt_version))
        if prompt_hash:
            clauses.append("prompt_hash = ?")
            params.append(str(prompt_hash))
        if status:
            clauses.append("status = ?")
            params.append(str(status))
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(float(since))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(1000, int(limit)))
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM traces {where} ORDER BY created_at DESC LIMIT ?",
                (*params, lim),
            )
        traces = [self._trace_row(r) for r in rows if r is not None]
        clean_traces: list[dict[str, Any]] = [t for t in traces if t is not None]
        return {
            "traces": clean_traces,
            "summary": self._summarize(clean_traces),
        }

    def get_error_spans_for_traces(
        self,
        trace_ids: Sequence[str],
    ) -> dict[str, list[dict[str, Any]]]:
        """Batch-load failed/error spans grouped by ``trace_id``."""
        ids = [str(tid).strip() for tid in trace_ids if isinstance(tid, str) and tid.strip()]
        if not ids:
            return {}
        out: dict[str, list[dict[str, Any]]] = {}
        chunk_size = 200
        for start in range(0, len(ids), chunk_size):
            batch = ids[start : start + chunk_size]
            placeholders = ", ".join("?" for _ in batch)
            with self._lock:
                rows = self._store.fetchall(
                    f"SELECT trace_id, span_id, name, kind, status "
                    f"FROM trace_spans WHERE trace_id IN ({placeholders}) "
                    "AND LOWER(status) IN ('error', 'failed') ORDER BY started_at ASC",
                    tuple(batch),
                )
            for r in rows:
                tid = str(r["trace_id"] or "")
                if tid:
                    out.setdefault(tid, []).append({
                        "trace_id": tid,
                        "span_id": r["span_id"],
                        "name": r["name"],
                        "kind": r["kind"],
                        "status": r["status"],
                    })
        return out

    def compare_prompts(
        self,
        baseline: str,
        candidate: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Compare traces for two prompt versions or hashes side-by-side."""
        base_id = str(baseline or "").strip()
        cand_id = str(candidate or "").strip()
        if not base_id or not cand_id:
            raise ValueError("baseline and candidate prompt identifiers are required")

        def _fetch(ident: str) -> list[dict[str, Any]]:
            clauses = ["(prompt_version = ? OR prompt_hash = ?)"]
            params: list[Any] = [ident, ident]
            if workspace_id:
                clauses.append("workspace_id = ?")
                params.append(str(workspace_id))
            with self._lock:
                rows = self._store.fetchall(
                    f"SELECT * FROM traces WHERE {' AND '.join(clauses)} ORDER BY created_at DESC",
                    tuple(params),
                )
            return [t for r in rows if (t := self._trace_row(r)) is not None]

        base_summary = self._summarize(_fetch(base_id))
        cand_summary = self._summarize(_fetch(cand_id))
        eval_delta = None
        if base_summary["avg_eval_score"] is not None and cand_summary["avg_eval_score"] is not None:
            eval_delta = round(cand_summary["avg_eval_score"] - base_summary["avg_eval_score"], 4)
        return {
            "baseline": {"identifier": base_id, **base_summary},
            "candidate": {"identifier": cand_id, **cand_summary},
            "deltas": {
                "latency_ms_delta": round(cand_summary["avg_latency_ms"] - base_summary["avg_latency_ms"], 2),
                "p95_latency_ms_delta": round(cand_summary["p95_latency_ms"] - base_summary["p95_latency_ms"], 2),
                "ttft_ms_delta": round(cand_summary["avg_ttft_ms"] - base_summary["avg_ttft_ms"], 2),
                "cost_usd_delta": round(cand_summary["avg_cost_usd"] - base_summary["avg_cost_usd"], 6),
                "cache_hit_rate_delta": round(cand_summary["avg_cache_hit_rate"] - base_summary["avg_cache_hit_rate"], 4),
                "error_rate_delta": round(cand_summary["error_rate"] - base_summary["error_rate"], 4),
                "eval_score_delta": eval_delta,
            },
        }


PromptVersionRegistry = TraceAnalyticsStore

_STORE_LOCK = threading.Lock()
_DEFAULT_STORE: TraceAnalyticsStore | None = None


def get_trace_analytics_store() -> TraceAnalyticsStore:
    """Return process-wide TraceAnalyticsStore singleton."""
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = TraceAnalyticsStore()
        return _DEFAULT_STORE


def reset_trace_analytics_store() -> None:
    """Close and reset process-wide TraceAnalyticsStore singleton."""
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is not None:
            _DEFAULT_STORE.close()
            _DEFAULT_STORE = None


__all__ = [
    "PromptVersionRegistry",
    "TraceAnalyticsStore",
    "get_trace_analytics_store",
    "reset_trace_analytics_store",
]
