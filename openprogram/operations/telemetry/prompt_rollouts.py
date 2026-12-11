"""Deterministic prompt canary rollouts with automated SLA rollback."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from openprogram.state.paths import get_state_dir
from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store

MAX_TEMPLATE_BODY_BYTES = 64 * 1024
_PROMPT_ROLLOUT_PUBSUB_CH = "telemetry:prompt_rollouts"

_MIGRATIONS: tuple[SchemaMigration, ...] = (
    SchemaMigration(
        version=1,
        description="prompt canary rollouts and outcome telemetry",
        sql_sqlite="""
            CREATE TABLE IF NOT EXISTS prompt_rollouts (
                workspace_id TEXT NOT NULL,
                prompt_name TEXT NOT NULL,
                baseline_version INTEGER NOT NULL,
                canary_version INTEGER,
                canary_percent INTEGER NOT NULL DEFAULT 0,
                min_samples INTEGER NOT NULL DEFAULT 20,
                max_error_rate REAL NOT NULL DEFAULT 0.05,
                max_p95_latency_ms REAL NOT NULL DEFAULT 5000.0,
                auto_rollback INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'active',
                rollback_reason TEXT,
                started_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (workspace_id, prompt_name)
            );
            CREATE TABLE IF NOT EXISTS prompt_rollout_outcomes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id TEXT NOT NULL,
                prompt_name TEXT NOT NULL,
                version INTEGER NOT NULL,
                ok INTEGER NOT NULL,
                latency_ms REAL NOT NULL,
                recorded_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_prompt_rollout_outcomes_lookup
                ON prompt_rollout_outcomes (workspace_id, prompt_name, version, recorded_at);
        """,
    ),
    SchemaMigration(
        version=2,
        description="full versioned prompt templates for live rollout assembly",
        sql_sqlite="""
            CREATE TABLE IF NOT EXISTS prompt_templates (
                workspace_id TEXT NOT NULL,
                prompt_name TEXT NOT NULL,
                version INTEGER NOT NULL,
                template_body TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'append',
                content_sha256 TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (workspace_id, prompt_name, version)
            );
        """,
        sql_postgres="""
            CREATE TABLE IF NOT EXISTS prompt_templates (
                workspace_id TEXT NOT NULL,
                prompt_name TEXT NOT NULL,
                version INTEGER NOT NULL,
                template_body TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'append',
                content_sha256 TEXT NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (workspace_id, prompt_name, version)
            );
        """,
    ),
)


@dataclass(slots=True)
class PromptRolloutConfig:
    """Durable canary rollout configuration for a named prompt."""

    prompt_name: str
    workspace_id: str = "default"
    baseline_version: int = 1
    canary_version: int | None = None
    canary_percent: int = 0
    min_samples: int = 20
    max_error_rate: float = 0.05
    max_p95_latency_ms: float = 5000.0
    auto_rollback: bool = True
    status: str = "active"
    rollback_reason: str | None = None
    started_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm_ws(workspace_id: str | None) -> str:
    value = str(workspace_id or "default").strip()
    return value or "default"


def _norm_name(prompt_name: str) -> str:
    value = str(prompt_name or "").strip()
    if not value:
        raise ValueError("prompt_name must be non-empty")
    return value


def _bucket_for_key(workspace_id: str, prompt_name: str, sticky_key: str) -> int:
    digest = hashlib.sha256(f"{workspace_id}:{prompt_name}:{sticky_key}".encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % 100


def _compute_stats(rows: list[Any], version: int) -> dict[str, Any]:
    count = len(rows)
    if count == 0:
        return {
            "version": int(version),
            "samples": 0,
            "errors": 0,
            "error_rate": 0.0,
            "avg_latency_ms": 0.0,
            "p95_latency_ms": 0.0,
        }
    errors = sum(1 for row in rows if int(row["ok"]) == 0)
    latencies = sorted(max(0.0, float(row["latency_ms"])) for row in rows)
    p95_idx = min(count - 1, max(0, math.ceil(0.95 * count) - 1))
    return {
        "version": int(version),
        "samples": count,
        "errors": errors,
        "error_rate": round(errors / count, 6),
        "avg_latency_ms": round(sum(latencies) / count, 3),
        "p95_latency_ms": round(latencies[p95_idx], 3),
    }


class PromptRolloutManager:
    """Manages prompt canary traffic splitting, outcome collection, and auto-rollback."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        resolved = Path(db_path) if db_path is not None else (get_state_dir() / "evals" / "prompt_rollouts.sqlite")
        resolved.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = resolved
        self._store: RelationalStore = open_relational_store("prompt_rollouts", resolved)
        self._store.apply_migrations("prompt_rollouts", _MIGRATIONS)
        self._lock = threading.RLock()
        self._pubsub_drain_lock = threading.Lock()
        self._pubsub_cursor = 0
        self._listeners: list[Callable[[dict[str, Any]], Any]] = []
        with contextlib.suppress(Exception):
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if distributed_coordination_enabled():
                head_fn = getattr(get_state_backend_adapter(), "head_seq", None)
                if callable(head_fn):
                    self._pubsub_cursor = max(0, int(head_fn(_PROMPT_ROLLOUT_PUBSUB_CH)))

    def close(self) -> None:
        with self._lock:
            self._store.close()

    def register_rollout_listener(self, listener: Callable[[dict[str, Any]], Any]) -> None:
        """Subscribe to cluster-wide prompt rollout change events."""
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def unregister_rollout_listener(self, listener: Callable[[dict[str, Any]], Any]) -> None:
        """Remove a previously registered rollout listener."""
        with self._lock:
            self._listeners = [fn for fn in self._listeners if fn is not listener]

    def _emit_listeners(self, event: dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for fn in listeners:
            with contextlib.suppress(Exception):
                fn(dict(event))

    def _publish_rollout_event(
        self,
        event_type: str,
        workspace_id: str,
        prompt_name: str,
        rollout: dict[str, Any],
    ) -> None:
        event = {
            "event": event_type,
            "workspace_id": workspace_id,
            "prompt_name": prompt_name,
            "rollout": dict(rollout),
            "ts": time.time(),
        }
        with contextlib.suppress(Exception):
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if distributed_coordination_enabled():
                get_state_backend_adapter().publish(
                    _PROMPT_ROLLOUT_PUBSUB_CH,
                    json.dumps(event, ensure_ascii=False, separators=(",", ":"), default=str),
                )
        self._emit_listeners(event)

    def sync_cluster_events(self, *, limit: int = 100) -> int:
        """Drain remote prompt-rollout/canary rollback PubSub events into local listeners."""
        events: list[dict[str, Any]] = []
        with contextlib.suppress(Exception):
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if not distributed_coordination_enabled():
                return 0
            adapter = get_state_backend_adapter()
            with self._pubsub_drain_lock:
                page_limit = max(1, int(limit))
                for _ in range(64):
                    rows = adapter.replay_since(_PROMPT_ROLLOUT_PUBSUB_CH, self._pubsub_cursor, limit=page_limit)
                    if not rows:
                        break
                    last_seq = int(rows[-1][0])
                    if last_seq <= self._pubsub_cursor:
                        break
                    self._pubsub_cursor = last_seq
                    for _seq, raw in rows:
                        try:
                            doc = json.loads(raw) if isinstance(raw, str) else raw
                        except (TypeError, ValueError):
                            continue
                        if isinstance(doc, dict):
                            events.append(doc)
                    if len(rows) < page_limit:
                        break
        for ev in events:
            self._emit_listeners(ev)
        return len(events)

    def _row_to_config(self, row: Any) -> PromptRolloutConfig:
        return PromptRolloutConfig(
            prompt_name=str(row["prompt_name"]),
            workspace_id=str(row["workspace_id"]),
            baseline_version=int(row["baseline_version"]),
            canary_version=int(row["canary_version"]) if row["canary_version"] is not None else None,
            canary_percent=int(row["canary_percent"]),
            min_samples=int(row["min_samples"]),
            max_error_rate=float(row["max_error_rate"]),
            max_p95_latency_ms=float(row["max_p95_latency_ms"]),
            auto_rollback=bool(int(row["auto_rollback"])),
            status=str(row["status"]),
            rollback_reason=str(row["rollback_reason"]) if row["rollback_reason"] is not None else None,
            started_at=float(row["started_at"]),
            updated_at=float(row["updated_at"]),
        )

    def _get_config_locked(self, ws: str, name: str) -> PromptRolloutConfig | None:
        row = self._store.fetchone(
            "SELECT * FROM prompt_rollouts WHERE workspace_id = ? AND prompt_name = ?",
            (ws, name),
        )
        return self._row_to_config(row) if row is not None else None

    def _stats_for_config_locked(self, cfg: PromptRolloutConfig) -> dict[str, dict[str, Any]]:
        versions = [cfg.baseline_version]
        if cfg.canary_version is not None and cfg.canary_version != cfg.baseline_version:
            versions.append(cfg.canary_version)
        stats: dict[str, dict[str, Any]] = {}
        for ver in versions:
            rows = self._store.fetchall(
                """
                SELECT ok, latency_ms FROM prompt_rollout_outcomes
                WHERE workspace_id = ? AND prompt_name = ? AND version = ? AND recorded_at >= ?
                ORDER BY id DESC LIMIT 5000
                """,
                (cfg.workspace_id, cfg.prompt_name, int(ver), cfg.started_at),
            )
            stats[str(ver)] = _compute_stats(rows, ver)
        return stats

    def set_rollout(
        self,
        prompt_name: str,
        *,
        workspace_id: str | None = None,
        baseline_version: int = 1,
        canary_version: int | None = None,
        canary_percent: int = 0,
        min_samples: int = 20,
        max_error_rate: float = 0.05,
        max_p95_latency_ms: float = 5000.0,
        auto_rollback: bool = True,
        clear_outcomes: bool = True,
    ) -> dict[str, Any]:
        name = _norm_name(prompt_name)
        ws = _norm_ws(workspace_id)
        base_ver = int(baseline_version)
        if base_ver < 1:
            raise ValueError("baseline_version must be >= 1")
        can_ver = int(canary_version) if canary_version is not None else None
        if can_ver is not None and can_ver < 1:
            raise ValueError("canary_version must be >= 1")
        pct = int(canary_percent)
        if pct < 0 or pct > 100:
            raise ValueError("canary_percent must be between 0 and 100")
        min_samp = int(min_samples)
        if min_samp < 1:
            raise ValueError("min_samples must be >= 1")
        err_limit = float(max_error_rate)
        if not math.isfinite(err_limit) or err_limit < 0.0 or err_limit > 1.0:
            raise ValueError("max_error_rate must be finite in [0.0, 1.0]")
        lat_limit = float(max_p95_latency_ms)
        if not math.isfinite(lat_limit) or lat_limit <= 0.0:
            raise ValueError("max_p95_latency_ms must be finite and > 0")

        now = time.time()
        with self._lock, self._store.transaction():
            existing = self._get_config_locked(ws, name)
            started_at = now if (clear_outcomes or existing is None) else existing.started_at
            if clear_outcomes:
                self._store.execute(
                    "DELETE FROM prompt_rollout_outcomes WHERE workspace_id = ? AND prompt_name = ?",
                    (ws, name),
                )
            self._store.execute(
                """
                INSERT INTO prompt_rollouts (
                    workspace_id, prompt_name, baseline_version, canary_version,
                    canary_percent, min_samples, max_error_rate, max_p95_latency_ms,
                    auto_rollback, status, rollback_reason, started_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL, ?, ?)
                ON CONFLICT(workspace_id, prompt_name) DO UPDATE SET
                    baseline_version = excluded.baseline_version,
                    canary_version = excluded.canary_version,
                    canary_percent = excluded.canary_percent,
                    min_samples = excluded.min_samples,
                    max_error_rate = excluded.max_error_rate,
                    max_p95_latency_ms = excluded.max_p95_latency_ms,
                    auto_rollback = excluded.auto_rollback,
                    status = 'active',
                    rollback_reason = NULL,
                    started_at = excluded.started_at,
                    updated_at = excluded.updated_at
                """,
                (
                    ws,
                    name,
                    base_ver,
                    can_ver,
                    pct,
                    min_samp,
                    err_limit,
                    lat_limit,
                    1 if auto_rollback else 0,
                    started_at,
                    now,
                ),
            )
            cfg = self._get_config_locked(ws, name)
            assert cfg is not None
            payload = {"rollout": cfg.to_dict(), "stats": self._stats_for_config_locked(cfg)}
        self._publish_rollout_event("set", ws, name, payload["rollout"])
        return payload

    def get_rollout(self, prompt_name: str, *, workspace_id: str | None = None) -> dict[str, Any] | None:
        self.sync_cluster_events()
        name = _norm_name(prompt_name)
        ws = _norm_ws(workspace_id)
        with self._lock:
            cfg = self._get_config_locked(ws, name)
            if cfg is None:
                return None
            return {"rollout": cfg.to_dict(), "stats": self._stats_for_config_locked(cfg)}

    def list_rollouts(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        ws = _norm_ws(workspace_id)
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM prompt_rollouts WHERE workspace_id = ? ORDER BY prompt_name ASC",
                (ws,),
            )
            items: list[dict[str, Any]] = []
            for row in rows:
                cfg = self._row_to_config(row)
                items.append({"rollout": cfg.to_dict(), "stats": self._stats_for_config_locked(cfg)})
            return items

    def register_template(
        self,
        prompt_name: str,
        version: int,
        template_body: str,
        *,
        workspace_id: str | None = None,
        mode: str = "append",
    ) -> dict[str, Any]:
        """Store or update full template content for ``(workspace_id, prompt_name, version)``."""
        name = _norm_name(prompt_name)
        ws = _norm_ws(workspace_id)
        if isinstance(version, bool):
            raise ValueError("version must be an integer >= 1")
        ver = int(version)
        if ver < 1:
            raise ValueError("version must be >= 1")
        if not isinstance(template_body, str) or not template_body.strip():
            raise ValueError("template_body must be a non-empty string")
        if len(template_body.encode("utf-8")) > MAX_TEMPLATE_BODY_BYTES:
            raise ValueError(f"template_body exceeds max size ({MAX_TEMPLATE_BODY_BYTES} bytes)")
        clean_mode = str(mode or "append").strip().lower()
        if clean_mode not in {"append", "prepend", "replace"}:
            raise ValueError(f"unsupported template mode: {mode!r}")
        digest = hashlib.sha256(template_body.encode("utf-8")).hexdigest()
        now = time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO prompt_templates (
                    workspace_id, prompt_name, version, template_body, mode, content_sha256, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(workspace_id, prompt_name, version) DO UPDATE SET
                    template_body = excluded.template_body,
                    mode = excluded.mode,
                    content_sha256 = excluded.content_sha256,
                    updated_at = excluded.updated_at
                """,
                (ws, name, ver, template_body, clean_mode, digest, now),
            )
        return {
            "prompt_name": name,
            "workspace_id": ws,
            "version": ver,
            "template_body": template_body,
            "mode": clean_mode,
            "prompt_hash": digest,
            "updated_at": now,
        }

    def get_template(
        self,
        prompt_name: str,
        version: int,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Retrieve registered template content for ``(workspace_id, prompt_name, version)``."""
        name = _norm_name(prompt_name)
        ws = _norm_ws(workspace_id)
        ver = max(1, int(version))
        with self._lock:
            row = self._store.fetchone(
                """
                SELECT workspace_id, prompt_name, version, template_body, mode, content_sha256, updated_at
                FROM prompt_templates
                WHERE workspace_id = ? AND prompt_name = ? AND version = ?
                """,
                (ws, name, ver),
            )
        if row is None:
            return None
        return {
            "workspace_id": str(row["workspace_id"]),
            "prompt_name": str(row["prompt_name"]),
            "version": int(row["version"]),
            "template_body": str(row["template_body"]),
            "mode": str(row["mode"] or "append"),
            "prompt_hash": str(row["content_sha256"]),
            "updated_at": float(row["updated_at"] or 0.0),
        }

    def resolve_version(
        self,
        prompt_name: str,
        *,
        workspace_id: str | None = None,
        sticky_key: str | None = None,
        default_version: int = 1,
    ) -> dict[str, Any]:
        self.sync_cluster_events()
        name = _norm_name(prompt_name)
        ws = _norm_ws(workspace_id)
        with self._lock:
            cfg = self._get_config_locked(ws, name)
        if cfg is None:
            ver = max(1, int(default_version))
            out: dict[str, Any] = {
                "prompt_name": name,
                "workspace_id": ws,
                "version": ver,
                "arm": "default",
                "bucket": None,
                "status": "unconfigured",
            }
        else:
            key = str(sticky_key).strip() if sticky_key is not None else ""
            bucket = _bucket_for_key(ws, name, key or uuid.uuid4().hex)
            if (
                cfg.status == "active"
                and cfg.canary_version is not None
                and cfg.canary_percent > 0
                and bucket < cfg.canary_percent
            ):
                ver = cfg.canary_version
                arm = "canary"
            else:
                ver = cfg.baseline_version
                arm = "baseline"
            out = {
                "prompt_name": name,
                "workspace_id": ws,
                "version": ver,
                "arm": arm,
                "bucket": bucket,
                "status": cfg.status,
            }
        tpl = self.get_template(name, int(out["version"]), workspace_id=ws)
        if tpl is not None:
            out["template_body"] = tpl["template_body"]
            out["template_mode"] = tpl["mode"]
            out["prompt_hash"] = tpl["prompt_hash"]
        return out

    def record_outcome(
        self,
        prompt_name: str,
        version: int,
        *,
        ok: bool,
        latency_ms: float = 0.0,
        workspace_id: str | None = None,
        evaluate: bool = True,
    ) -> dict[str, Any]:
        name = _norm_name(prompt_name)
        ws = _norm_ws(workspace_id)
        ver = int(version)
        if ver < 1:
            raise ValueError("version must be >= 1")
        lat = float(latency_ms)
        if not math.isfinite(lat) or lat < 0.0:
            raise ValueError("latency_ms must be finite and >= 0")
        now = time.time()
        with self._lock:
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO prompt_rollout_outcomes (
                        workspace_id, prompt_name, version, ok, latency_ms, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (ws, name, ver, 1 if ok else 0, lat, now),
                )
            evaluation = None
            if evaluate:
                cfg = self._get_config_locked(ws, name)
                if cfg is not None and cfg.status == "active" and cfg.canary_version == ver:
                    evaluation = self._evaluate_canary_locked(cfg)
        if isinstance(evaluation, dict) and evaluation.get("action") in {"rolled_back", "degraded"}:
            self._publish_rollout_event(
                "rollback" if evaluation.get("rolled_back") else "degraded",
                ws,
                name,
                evaluation.get("rollout") or {},
            )
        return {"recorded": True, "version": ver, "evaluation": evaluation}

    def _evaluate_canary_locked(self, cfg: PromptRolloutConfig) -> dict[str, Any]:
        stats = self._stats_for_config_locked(cfg)
        if cfg.status != "active" or cfg.canary_version is None:
            return {
                "action": "none",
                "rolled_back": cfg.status == "rolled_back",
                "reason": cfg.rollback_reason,
                "rollout": cfg.to_dict(),
                "stats": stats,
            }
        canary_stats = stats.get(str(cfg.canary_version), _compute_stats([], cfg.canary_version))
        if canary_stats["samples"] < cfg.min_samples:
            return {
                "action": "insufficient_samples",
                "rolled_back": False,
                "reason": None,
                "rollout": cfg.to_dict(),
                "stats": stats,
            }
        breaches: list[str] = []
        if canary_stats["error_rate"] > cfg.max_error_rate:
            breaches.append(
                f"canary error_rate={canary_stats['error_rate']:.4f} > max_error_rate={cfg.max_error_rate:.4f}"
            )
        if canary_stats["p95_latency_ms"] > cfg.max_p95_latency_ms:
            breaches.append(
                f"canary p95_latency_ms={canary_stats['p95_latency_ms']:.2f} > max_p95_latency_ms={cfg.max_p95_latency_ms:.2f}"
            )
        if not breaches:
            return {
                "action": "healthy",
                "rolled_back": False,
                "reason": None,
                "rollout": cfg.to_dict(),
                "stats": stats,
            }
        reason = "; ".join(breaches)
        if cfg.auto_rollback:
            now = time.time()
            with self._store.transaction():
                self._store.execute(
                    """
                    UPDATE prompt_rollouts
                    SET status = 'rolled_back', canary_percent = 0, rollback_reason = ?, updated_at = ?
                    WHERE workspace_id = ? AND prompt_name = ?
                    """,
                    (reason, now, cfg.workspace_id, cfg.prompt_name),
                )
            updated = self._get_config_locked(cfg.workspace_id, cfg.prompt_name)
            assert updated is not None
            return {
                "action": "rolled_back",
                "rolled_back": True,
                "reason": reason,
                "rollout": updated.to_dict(),
                "stats": stats,
            }
        return {
            "action": "degraded",
            "rolled_back": False,
            "reason": reason,
            "rollout": cfg.to_dict(),
            "stats": stats,
        }

    def evaluate_canary(self, prompt_name: str, *, workspace_id: str | None = None) -> dict[str, Any]:
        name = _norm_name(prompt_name)
        ws = _norm_ws(workspace_id)
        with self._lock:
            cfg = self._get_config_locked(ws, name)
            if cfg is None:
                raise KeyError(f"unknown prompt rollout: {name}")
            evaluation = self._evaluate_canary_locked(cfg)
        if evaluation.get("action") in {"rolled_back", "degraded"}:
            self._publish_rollout_event(
                "rollback" if evaluation.get("rolled_back") else "degraded",
                ws,
                name,
                evaluation.get("rollout") or {},
            )
        return evaluation

    def promote_canary(self, prompt_name: str, *, workspace_id: str | None = None) -> dict[str, Any]:
        name = _norm_name(prompt_name)
        ws = _norm_ws(workspace_id)
        with self._lock:
            cfg = self._get_config_locked(ws, name)
            if cfg is None:
                raise KeyError(f"unknown prompt rollout: {name}")
            if cfg.canary_version is None:
                raise ValueError(f"prompt {name} has no canary_version to promote")
            now = time.time()
            with self._store.transaction():
                self._store.execute(
                    """
                    UPDATE prompt_rollouts
                    SET baseline_version = ?, canary_percent = 0, status = 'promoted',
                        rollback_reason = NULL, updated_at = ?
                    WHERE workspace_id = ? AND prompt_name = ?
                    """,
                    (cfg.canary_version, now, ws, name),
                )
            updated = self._get_config_locked(ws, name)
            assert updated is not None
            payload = {"rollout": updated.to_dict(), "stats": self._stats_for_config_locked(updated)}
        self._publish_rollout_event("promote", ws, name, payload["rollout"])
        return payload


_MANAGER_LOCK = threading.Lock()
_DEFAULT_MANAGER: PromptRolloutManager | None = None
_MANAGER_STATE_DIR: Path | None = None


def get_prompt_rollout_manager(db_path: str | Path | None = None) -> PromptRolloutManager:
    """Return the process-wide PromptRolloutManager singleton (profile-aware)."""
    global _DEFAULT_MANAGER, _MANAGER_STATE_DIR
    with _MANAGER_LOCK:
        if db_path is not None:
            if _DEFAULT_MANAGER is not None:
                _DEFAULT_MANAGER.close()
            _DEFAULT_MANAGER = PromptRolloutManager(db_path)
            _MANAGER_STATE_DIR = Path(db_path).parent
            return _DEFAULT_MANAGER
        current_dir = get_state_dir()
        if _DEFAULT_MANAGER is None or _MANAGER_STATE_DIR != current_dir:
            if _DEFAULT_MANAGER is not None:
                _DEFAULT_MANAGER.close()
            _DEFAULT_MANAGER = PromptRolloutManager()
            _MANAGER_STATE_DIR = current_dir
        return _DEFAULT_MANAGER


def reset_prompt_rollout_manager() -> None:
    """Close and clear the cached PromptRolloutManager singleton (for tests)."""
    global _DEFAULT_MANAGER, _MANAGER_STATE_DIR
    with _MANAGER_LOCK:
        if _DEFAULT_MANAGER is not None:
            _DEFAULT_MANAGER.close()
        _DEFAULT_MANAGER = None
        _MANAGER_STATE_DIR = None


async def async_set_prompt_rollout(manager: PromptRolloutManager, prompt_name: str, **kwargs: Any) -> dict[str, Any]:
    """Run ``set_rollout`` on a worker thread for FastAPI route handlers."""
    return await asyncio.to_thread(manager.set_rollout, prompt_name, **kwargs)


async def async_get_prompt_rollout(manager: PromptRolloutManager, prompt_name: str, **kwargs: Any) -> dict[str, Any] | None:
    """Run ``get_rollout`` on a worker thread."""
    return await asyncio.to_thread(manager.get_rollout, prompt_name, **kwargs)


async def async_resolve_prompt_version(manager: PromptRolloutManager, prompt_name: str, **kwargs: Any) -> dict[str, Any]:
    """Run ``resolve_version`` on a worker thread."""
    return await asyncio.to_thread(manager.resolve_version, prompt_name, **kwargs)


async def async_record_prompt_outcome(
    manager: PromptRolloutManager, prompt_name: str, version: int, **kwargs: Any
) -> dict[str, Any]:
    """Run ``record_outcome`` on a worker thread."""
    return await asyncio.to_thread(manager.record_outcome, prompt_name, version, **kwargs)


async def async_evaluate_prompt_canary(manager: PromptRolloutManager, prompt_name: str, **kwargs: Any) -> dict[str, Any]:
    """Run ``evaluate_canary`` on a worker thread."""
    return await asyncio.to_thread(manager.evaluate_canary, prompt_name, **kwargs)


async def async_promote_prompt_canary(manager: PromptRolloutManager, prompt_name: str, **kwargs: Any) -> dict[str, Any]:
    """Run ``promote_canary`` on a worker thread."""
    return await asyncio.to_thread(manager.promote_canary, prompt_name, **kwargs)


async def async_register_prompt_template(
    manager: PromptRolloutManager, prompt_name: str, version: int, template_body: str, **kwargs: Any
) -> dict[str, Any]:
    """Run ``register_template`` on a worker thread."""
    return await asyncio.to_thread(manager.register_template, prompt_name, version, template_body, **kwargs)


async def async_get_prompt_template(
    manager: PromptRolloutManager, prompt_name: str, version: int, **kwargs: Any
) -> dict[str, Any] | None:
    """Run ``get_template`` on a worker thread."""
    return await asyncio.to_thread(manager.get_template, prompt_name, version, **kwargs)


__all__ = [
    "MAX_TEMPLATE_BODY_BYTES",
    "PromptRolloutConfig",
    "PromptRolloutManager",
    "async_evaluate_prompt_canary",
    "async_get_prompt_rollout",
    "async_get_prompt_template",
    "async_promote_prompt_canary",
    "async_record_prompt_outcome",
    "async_register_prompt_template",
    "async_resolve_prompt_version",
    "async_set_prompt_rollout",
    "get_prompt_rollout_manager",
    "reset_prompt_rollout_manager",
]
