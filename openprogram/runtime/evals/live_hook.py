"""Hot-path registry connecting workspace online guardrail pipelines to live /v1/* & turn responses."""
from __future__ import annotations

import json
import logging
from pathlib import Path
import threading
import time
from typing import Any

from openprogram.runtime.evals.online_guardrails import (
    GuardrailPipeline,
    GuardrailReport,
    get_guardrail_pipeline,
)
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import SchemaMigration, open_relational_store

_log = logging.getLogger(__name__)

_POLICY_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="workspace online guardrail policies",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS guardrail_policies ("
            "workspace_id TEXT PRIMARY KEY, "
            "enabled INTEGER NOT NULL DEFAULT 1, "
            "mode TEXT NOT NULL DEFAULT 'enforce', "
            "rules_json TEXT NOT NULL DEFAULT '{}', "
            "updated_at REAL NOT NULL DEFAULT 0"
            ");"
        ),
        sql_postgres=(
            "CREATE TABLE IF NOT EXISTS guardrail_policies ("
            "workspace_id TEXT PRIMARY KEY, "
            "enabled INTEGER NOT NULL DEFAULT 1, "
            "mode TEXT NOT NULL DEFAULT 'enforce', "
            "rules_json TEXT NOT NULL DEFAULT '{}', "
            "updated_at DOUBLE PRECISION NOT NULL DEFAULT 0"
            ");"
        ),
    ),
)


class LiveGuardrailRegistry:
    """Thread-safe tenant/workspace registry for inline production :class:`GuardrailPipeline` enforcement."""

    def __init__(self, *, db_path: Path | str | None = None, store: Any | None = None) -> None:
        self._lock = threading.RLock()
        self._pipelines: dict[str, tuple[GuardrailPipeline, str, dict[str, Any] | None]] = {}
        self._db_path = Path(db_path) if db_path is not None else None
        self._store = store
        self._pubsub_seq: int = 0
        self._pubsub_drain_lock = threading.Lock()

    @staticmethod
    def _publish_invalidation(ws: str) -> None:
        try:
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if distributed_coordination_enabled():
                get_state_backend_adapter().publish("guardrails:invalidate", ws)
        except Exception:
            _log.debug("guardrail pubsub invalidation skipped", exc_info=True)

    def _drain_remote_invalidations(self) -> None:
        try:
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if not distributed_coordination_enabled():
                return
            all_events: list[tuple[int, Any]] = []
            saturated = False
            with self._pubsub_drain_lock:
                adapter = get_state_backend_adapter()
                for _ in range(64):
                    events = adapter.replay_since("guardrails:invalidate", self._pubsub_seq, limit=64)
                    if not events:
                        break
                    last_seq = int(events[-1][0])
                    if last_seq <= self._pubsub_seq:
                        break
                    self._pubsub_seq = last_seq
                    all_events.extend(events)
                    if len(events) < 64:
                        break
                else:
                    saturated = True
            if not all_events and not saturated:
                return
            with self._lock:
                if saturated:
                    self._pipelines.clear()
                    return
                for _seq, target_ws in all_events:
                    self._pipelines.pop(str(target_ws or "").strip() or "default", None)
        except Exception:
            _log.debug("guardrail pubsub replay skipped", exc_info=True)

    def _ensure_store(self) -> Any:
        with self._lock:
            if self._store is None:
                path = self._db_path or (get_state_dir() / "evals" / "guardrail_policies.db")
                st = open_relational_store("guardrail_policies", path)
                st.apply_migrations("guardrail_policies", _POLICY_MIGRATIONS)
                self._store = st
            else:
                self._store.apply_migrations("guardrail_policies", _POLICY_MIGRATIONS)
            return self._store

    @staticmethod
    def _norm_ws(workspace_id: str | None) -> str:
        clean = str(workspace_id or "default").strip()
        return clean or "default"

    def set_pipeline(
        self,
        workspace_id: str | None,
        pipeline: GuardrailPipeline | None,
        *,
        mode: str = "enforce",
        rules: dict[str, Any] | None = None,
    ) -> None:
        ws = self._norm_ws(workspace_id)
        with self._lock:
            if pipeline is None:
                self._pipelines.pop(ws, None)
            else:
                clean_rules = dict(rules) if isinstance(rules, dict) else None
                self._pipelines[ws] = (pipeline, str(mode or "enforce"), clean_rules)
        self._publish_invalidation(ws)

    def get_pipeline(self, workspace_id: str | None = None) -> GuardrailPipeline | None:
        self._drain_remote_invalidations()
        ws = self._norm_ws(workspace_id)
        with self._lock:
            entry = self._pipelines.get(ws) or self._pipelines.get("default")
            return entry[0] if entry is not None else None

    def set_policy(
        self,
        workspace_id: str | None,
        *,
        enabled: bool = True,
        mode: str = "enforce",
        rules: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ws = self._norm_ws(workspace_id)
        clean_mode = str(mode or "enforce").strip().lower()
        if clean_mode not in {"enforce", "shadow"}:
            raise ValueError(f"unsupported guardrail mode: {mode!r}")
        clean_rules = dict(rules) if isinstance(rules, dict) else {}
        now = time.time()
        st = self._ensure_store()
        with self._lock, st.transaction():
            st.execute(
                "INSERT INTO guardrail_policies (workspace_id, enabled, mode, rules_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(workspace_id) DO UPDATE SET "
                "enabled = excluded.enabled, mode = excluded.mode, "
                "rules_json = excluded.rules_json, updated_at = excluded.updated_at",
                (ws, 1 if enabled else 0, clean_mode, json.dumps(clean_rules, ensure_ascii=False), now),
            )
            if enabled:
                self._pipelines[ws] = (get_guardrail_pipeline(), clean_mode, clean_rules)
            else:
                self._pipelines.pop(ws, None)
        self._publish_invalidation(ws)
        return {
            "workspace_id": ws,
            "enabled": bool(enabled),
            "mode": clean_mode,
            "rules": clean_rules,
            "updated_at": now,
        }

    def get_policy(self, workspace_id: str | None = None) -> dict[str, Any] | None:
        ws = self._norm_ws(workspace_id)
        st = self._ensure_store()
        row = st.fetchone(
            "SELECT workspace_id, enabled, mode, rules_json, updated_at FROM guardrail_policies WHERE workspace_id = ?",
            (ws,),
        )
        if row is None:
            return None
        try:
            rules = json.loads(str(row["rules_json"] or "{}"))
        except ValueError:
            rules = {}
        return {
            "workspace_id": str(row["workspace_id"]),
            "enabled": bool(row["enabled"]),
            "mode": str(row["mode"] or "enforce"),
            "rules": rules if isinstance(rules, dict) else {},
            "updated_at": float(row["updated_at"] or 0.0),
        }

    def delete_policy(self, workspace_id: str | None = None) -> bool:
        ws = self._norm_ws(workspace_id)
        st = self._ensure_store()
        with self._lock, st.transaction():
            cur = st.execute("DELETE FROM guardrail_policies WHERE workspace_id = ?", (ws,))
            self._pipelines.pop(ws, None)
            deleted = int(getattr(cur, "rowcount", 0) or 0) > 0
        self._publish_invalidation(ws)
        return deleted

    def _resolve_entry(self, ws: str) -> tuple[GuardrailPipeline, str, dict[str, Any] | None] | None:
        self._drain_remote_invalidations()
        with self._lock:
            entry = self._pipelines.get(ws) or self._pipelines.get("default")
        if entry is not None:
            return entry
        try:
            pol = self.get_policy(ws) or (self.get_policy("default") if ws != "default" else None)
        except Exception:
            _log.debug("persisted guardrail policy lookup skipped for ws=%s", ws, exc_info=True)
            return None
        if pol is not None and pol.get("enabled"):
            resolved = (get_guardrail_pipeline(), str(pol.get("mode") or "enforce"), dict(pol.get("rules") or {}))
            with self._lock:
                self._pipelines[str(pol["workspace_id"])] = resolved
            return resolved
        return None

    def is_active(self, workspace_id: str | None = None) -> bool:
        return self._resolve_entry(self._norm_ws(workspace_id)) is not None

    def clear(self) -> None:
        with self._lock:
            self._pipelines.clear()
            if self._store is not None:
                try:
                    self._store.close()
                except Exception:
                    _log.debug("guardrail policy store close skipped", exc_info=True)
                self._store = None

    async def aevaluate_live(
        self,
        text: str,
        *,
        workspace_id: str | None = None,
        direction: str = "response_egress",
        trace_id: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> GuardrailReport | None:
        if not text:
            return None
        ws = self._norm_ws(workspace_id)
        entry = self._resolve_entry(ws)
        if entry is None:
            return None
        pipeline, mode, rules = entry
        ctx = {"direction": direction, **(context or {})}
        try:
            return await pipeline.aevaluate(
                text,
                mode=mode,
                rules=rules,
                trace_id=trace_id,
                workspace_id=ws,
                context=ctx,
            )
        except Exception:
            _log.debug("live guardrail evaluation skipped for workspace=%s", ws, exc_info=True)
            return None


_REG_LOCK = threading.Lock()
_DEFAULT_REGISTRY: LiveGuardrailRegistry | None = None


def get_live_guardrail_registry() -> LiveGuardrailRegistry:
    """Return the process-wide :class:`LiveGuardrailRegistry`."""
    global _DEFAULT_REGISTRY
    with _REG_LOCK:
        if _DEFAULT_REGISTRY is None:
            _DEFAULT_REGISTRY = LiveGuardrailRegistry()
        return _DEFAULT_REGISTRY


def reset_live_guardrail_registry() -> None:
    """Clear and reset the process-wide live guardrail registry (used in tests)."""
    global _DEFAULT_REGISTRY
    with _REG_LOCK:
        reg = _DEFAULT_REGISTRY
        _DEFAULT_REGISTRY = None
    if reg is not None:
        reg.clear()


class StreamingGuardrailFilter:
    """Holdback-window streaming guardrail evaluator with final full-response validation."""

    def __init__(
        self,
        registry: LiveGuardrailRegistry,
        *,
        workspace_id: str | None = None,
        direction: str = "response_egress",
        trace_id: str | None = None,
        holdback_chars: int = 96,
    ) -> None:
        self._registry = registry
        self._ws = registry._norm_ws(workspace_id)
        self._direction = direction
        self._trace_id = trace_id
        self._holdback = max(16, int(holdback_chars))
        self._carry = ""
        self._accumulated: list[str] = []

    async def apush(self, chunk: str) -> tuple[str, GuardrailReport | None]:
        if not chunk:
            return "", None
        if not self._registry.is_active(self._ws):
            return chunk, None
        buf = self._carry + chunk
        if len(buf) <= self._holdback:
            self._carry = buf
            return "", None
        emit_raw = buf[: -self._holdback]
        self._carry = buf[-self._holdback :]
        report = await self._registry.aevaluate_live(
            emit_raw,
            workspace_id=self._ws,
            direction=self._direction,
            trace_id=self._trace_id,
        )
        if report is not None and report.blocked:
            return "", report
        safe = (report.sanitized_text or emit_raw) if report is not None else emit_raw
        self._accumulated.append(safe)
        return safe, report

    async def afinish(self) -> tuple[str, GuardrailReport | None]:
        if not self._registry.is_active(self._ws):
            tail = self._carry
            self._carry = ""
            return tail, None
        tail = self._carry
        self._carry = ""
        tail_report = None
        safe_tail = tail
        if tail:
            tail_report = await self._registry.aevaluate_live(
                tail,
                workspace_id=self._ws,
                direction=self._direction,
                trace_id=self._trace_id,
            )
            if tail_report is not None and tail_report.blocked:
                return "", tail_report
            if tail_report is not None and tail_report.sanitized_text is not None:
                safe_tail = tail_report.sanitized_text
            self._accumulated.append(safe_tail)

        full_text = "".join(self._accumulated)
        if full_text:
            full_report = await self._registry.aevaluate_live(
                full_text,
                workspace_id=self._ws,
                direction=self._direction,
                trace_id=self._trace_id,
            )
            if full_report is not None and full_report.blocked:
                return "", full_report
            return safe_tail, full_report or tail_report
        return safe_tail, tail_report


__all__ = [
    "LiveGuardrailRegistry",
    "StreamingGuardrailFilter",
    "get_live_guardrail_registry",
    "reset_live_guardrail_registry",
]
