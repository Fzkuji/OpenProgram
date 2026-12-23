"""Declarative inbound webhook trigger rules with signature verification and idempotency."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any
import uuid

from openprogram.host.security.webhook_signatures import verify_provider_signature
from openprogram.state.secrets.envelope import decrypt_bytes, encrypt_bytes, is_envelope
from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store
from openprogram.state.store.session.files.placement import scoped_session_id

_TRIGGER_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create trigger_rules and trigger_dedup tables",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS trigger_rules ("
            "trigger_id TEXT PRIMARY KEY, "
            "name TEXT NOT NULL, "
            "workspace_id TEXT NOT NULL DEFAULT 'default', "
            "source TEXT NOT NULL, "
            "event_type TEXT NOT NULL, "
            "workflow_name TEXT NOT NULL, "
            "filter_json TEXT NOT NULL DEFAULT '{}', "
            "secret_enc_json TEXT NOT NULL, "
            "enabled INTEGER NOT NULL DEFAULT 1, "
            "created_at REAL NOT NULL, "
            "updated_at REAL NOT NULL);"
            "CREATE TABLE IF NOT EXISTS trigger_dedup ("
            "dedup_key TEXT PRIMARY KEY, "
            "trigger_id TEXT NOT NULL, "
            "execution_id TEXT NOT NULL, "
            "created_at REAL NOT NULL);"
        ),
    ),
    SchemaMigration(
        version=2,
        description="add swarm trigger target columns and trigger_dlq table",
        sql_sqlite=(
            "ALTER TABLE trigger_rules ADD COLUMN target_type TEXT NOT NULL DEFAULT 'workflow';"
            "ALTER TABLE trigger_rules ADD COLUMN target_config_json TEXT NOT NULL DEFAULT '{}';"
            "CREATE TABLE IF NOT EXISTS trigger_dlq ("
            "dlq_id TEXT PRIMARY KEY, "
            "trigger_id TEXT NOT NULL, "
            "workspace_id TEXT NOT NULL DEFAULT 'default', "
            "source TEXT NOT NULL, "
            "event_type TEXT NOT NULL, "
            "payload_json TEXT NOT NULL DEFAULT '{}', "
            "headers_json TEXT NOT NULL DEFAULT '{}', "
            "error TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'pending', "
            "replay_count INTEGER NOT NULL DEFAULT 0, "
            "replayed_execution_id TEXT, "
            "created_at REAL NOT NULL, "
            "updated_at REAL NOT NULL);"
            "CREATE INDEX IF NOT EXISTS idx_trigger_dlq_status "
            "ON trigger_dlq(status, created_at DESC);"
            "CREATE INDEX IF NOT EXISTS idx_trigger_dlq_ws_status "
            "ON trigger_dlq(workspace_id, status, created_at DESC);"
        ),
        sql_postgres=(
            "ALTER TABLE trigger_rules ADD COLUMN IF NOT EXISTS target_type TEXT NOT NULL DEFAULT 'workflow';"
            "ALTER TABLE trigger_rules ADD COLUMN IF NOT EXISTS target_config_json TEXT NOT NULL DEFAULT '{}';"
            "CREATE TABLE IF NOT EXISTS trigger_dlq ("
            "dlq_id TEXT PRIMARY KEY, "
            "trigger_id TEXT NOT NULL, "
            "workspace_id TEXT NOT NULL DEFAULT 'default', "
            "source TEXT NOT NULL, "
            "event_type TEXT NOT NULL, "
            "payload_json TEXT NOT NULL DEFAULT '{}', "
            "headers_json TEXT NOT NULL DEFAULT '{}', "
            "error TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'pending', "
            "replay_count INTEGER NOT NULL DEFAULT 0, "
            "replayed_execution_id TEXT, "
            "created_at DOUBLE PRECISION NOT NULL, "
            "updated_at DOUBLE PRECISION NOT NULL);"
            "CREATE INDEX IF NOT EXISTS idx_trigger_dlq_status "
            "ON trigger_dlq(status, created_at DESC);"
            "CREATE INDEX IF NOT EXISTS idx_trigger_dlq_ws_status "
            "ON trigger_dlq(workspace_id, status, created_at DESC);"
        ),
    ),
)

_SENSITIVE_HEADER_MARKERS = ("authorization", "cookie", "signature", "secret", "x-api-key", "token")
_SENSITIVE_PAYLOAD_MARKERS = (
    "secret",
    "token",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "signature",
    "private_key",
    "access_key",
    "client_secret",
)
_MAX_DLQ_PER_WORKSPACE = 1000
_MAX_SWARM_TRIGGER_TASKS = 32
_MAX_SWARM_TRIGGER_CONCURRENCY = 16
_MAX_SWARM_TRIGGER_BUDGET_USD = 1000.0


def _sanitize_dlq_payload(obj: Any, *, _depth: int = 0) -> Any:
    if _depth > 16:
        return "[TRUNCATED]"
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in list(obj.items())[:256]:
            ks = str(k)
            kl = ks.lower()
            if any(marker in kl for marker in _SENSITIVE_PAYLOAD_MARKERS):
                out[ks] = "[REDACTED]"
            else:
                out[ks] = _sanitize_dlq_payload(v, _depth=_depth + 1)
        return out
    if isinstance(obj, list):
        return [_sanitize_dlq_payload(item, _depth=_depth + 1) for item in obj[:256]]
    return obj


def _validate_swarm_target_config(target_config: dict[str, Any]) -> dict[str, Any]:
    from openprogram.state.store.project.work_board import validate_project_id

    cfg = dict(target_config or {})
    if "project_id" in cfg and cfg["project_id"] is not None:
        cfg["project_id"] = validate_project_id(str(cfg["project_id"]))
    if "max_concurrency" in cfg and cfg["max_concurrency"] is not None:
        mc = cfg["max_concurrency"]
        if isinstance(mc, bool) or not isinstance(mc, int) or mc < 1 or mc > _MAX_SWARM_TRIGGER_CONCURRENCY:
            raise ValueError(
                f"target_config.max_concurrency must be an integer between 1 and {_MAX_SWARM_TRIGGER_CONCURRENCY}"
            )
    if "budget_usd" in cfg and cfg["budget_usd"] is not None:
        raw_b = cfg["budget_usd"]
        if isinstance(raw_b, bool) or not isinstance(raw_b, (int, float)):
            raise ValueError("target_config.budget_usd must be numeric")
        bf = float(raw_b)
        if not math.isfinite(bf) or bf < 0.0 or bf > _MAX_SWARM_TRIGGER_BUDGET_USD:
            raise ValueError(
                f"target_config.budget_usd must be finite and <= {_MAX_SWARM_TRIGGER_BUDGET_USD}"
            )
        cfg["budget_usd"] = bf
    if "tasks" in cfg and cfg["tasks"] is not None:
        raw_tasks = cfg["tasks"]
        if not isinstance(raw_tasks, list):
            raise ValueError("target_config.tasks must be a list")
        if len(raw_tasks) > _MAX_SWARM_TRIGGER_TASKS:
            raise ValueError(f"target_config.tasks exceeds max ({_MAX_SWARM_TRIGGER_TASKS})")
        for idx, item in enumerate(raw_tasks):
            if not isinstance(item, dict):
                raise ValueError(f"target_config.tasks[{idx}] must be an object")
            prompt = item.get("prompt")
            if isinstance(prompt, str) and len(prompt) > 16384:
                raise ValueError(f"target_config.tasks[{idx}].prompt exceeds 16384 chars")
    return cfg


def _sanitize_trigger_headers(headers: dict[str, str]) -> dict[str, str]:
    clean: dict[str, str] = {}
    for k, v in (headers or {}).items():
        ks = str(k or "").strip().lower()
        if not ks or any(tok in ks for tok in _SENSITIVE_HEADER_MARKERS):
            continue
        clean[ks] = str(v)[:512]
    return clean


@dataclass(frozen=True)
class TriggerRule:
    trigger_id: str
    name: str
    source: str
    event_type: str
    workflow_name: str
    workspace_id: str = "default"
    filter_expr: dict[str, Any] = field(default_factory=dict)
    target_type: str = "workflow"
    target_config: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass(frozen=True)
class TriggerDispatchResult:
    matched: bool
    trigger_id: str
    deduplicated: bool = False
    execution_id: str | None = None
    reason: str | None = None
    target_type: str = "workflow"
    swarm_id: str | None = None
    dlq_id: str | None = None


@dataclass(frozen=True)
class TriggerDLQRecord:
    dlq_id: str
    trigger_id: str
    workspace_id: str
    source: str
    event_type: str
    payload: dict[str, Any]
    headers: dict[str, str]
    error: str
    status: str = "pending"
    replay_count: int = 0
    replayed_execution_id: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0


class TriggerRuleStore:
    """WAL SQLite / PostgreSQL store for declarative inbound webhook trigger rules and delivery deduplication."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        state_dir: Path | str | None = None,
        store: RelationalStore | None = None,
    ) -> None:
        self.path = Path(db_path)
        self._lock = threading.Lock()
        self._state_dir_override = Path(state_dir) if state_dir is not None else None
        self._store = store or open_relational_store("trigger_rules", self.path)
        self._store.apply_migrations("trigger_rules", _TRIGGER_MIGRATIONS)

    def close(self) -> None:
        with self._lock:
            self._store.close()

    def _state_dir(self) -> Path:
        if self._state_dir_override is not None:
            return self._state_dir_override
        if os.environ.get("OPENPROGRAM_DATA_DIR"):
            from openprogram.state.paths import get_state_dir

            return Path(get_state_dir())
        return self.path.parent.parent if self.path.parent.name == "webhooks" else self.path.parent

    def _seal_secret(self, secret: str) -> str:
        return json.dumps(encrypt_bytes(secret.encode("utf-8"), state_dir=self._state_dir()))

    def _open_secret(self, raw: str) -> str:
        if is_envelope(raw):
            return decrypt_bytes(raw, state_dir=self._state_dir()).decode("utf-8")
        return raw

    @staticmethod
    def _row_to_rule(row: Any) -> TriggerRule:
        t_type = str(row["target_type"] or "workflow") if "target_type" in row.keys() else "workflow"
        raw_tcfg = row["target_config_json"] if "target_config_json" in row.keys() else "{}"
        return TriggerRule(
            trigger_id=str(row["trigger_id"]),
            name=str(row["name"]),
            source=str(row["source"]),
            event_type=str(row["event_type"]),
            workflow_name=str(row["workflow_name"]),
            workspace_id=str(row["workspace_id"]),
            filter_expr=json.loads(row["filter_json"] or "{}"),
            target_type=t_type,
            target_config=json.loads(raw_tcfg or "{}"),
            enabled=bool(row["enabled"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def create_rule(
        self,
        *,
        name: str,
        source: str,
        event_type: str,
        workflow_name: str,
        workspace_id: str = "default",
        filter_expr: dict[str, Any] | None = None,
        secret: str | None = None,
        trigger_id: str | None = None,
        target_type: str = "workflow",
        target_config: dict[str, Any] | None = None,
    ) -> tuple[TriggerRule, str]:
        tid = trigger_id or f"trg_{uuid.uuid4().hex[:12]}"
        raw_secret = str(secret or f"tsec_{secrets.token_urlsafe(24)}")
        now = time.time()
        src = str(source or "openprogram").strip().lower()
        ev = str(event_type or "*").strip() or "*"
        ttype = str(target_type or "workflow").strip().lower()
        if ttype not in {"workflow", "swarm"}:
            raise ValueError("target_type must be 'workflow' or 'swarm'")
        wf = str(workflow_name or "").strip()
        if not wf and ttype == "workflow":
            raise ValueError("workflow_name is required")
        tcfg = dict(target_config or {})
        if ttype == "swarm":
            tcfg = _validate_swarm_target_config(tcfg)
        if not wf:
            wf = str(tcfg.get("project_id") or name or "swarm").strip() or "swarm"
        f_dict = dict(filter_expr or {})
        with self._lock:
            self._store.execute(
                """
                INSERT INTO trigger_rules (
                    trigger_id, name, workspace_id, source, event_type, workflow_name,
                    filter_json, secret_enc_json, enabled, created_at, updated_at,
                    target_type, target_config_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    tid,
                    str(name or wf),
                    workspace_id,
                    src,
                    ev,
                    wf,
                    json.dumps(f_dict),
                    self._seal_secret(raw_secret),
                    now,
                    now,
                    ttype,
                    json.dumps(tcfg),
                ),
            )
        return (
            TriggerRule(
                trigger_id=tid,
                name=str(name or wf),
                source=src,
                event_type=ev,
                workflow_name=wf,
                workspace_id=workspace_id,
                filter_expr=f_dict,
                target_type=ttype,
                target_config=tcfg,
                enabled=True,
                created_at=now,
                updated_at=now,
            ),
            raw_secret,
        )

    def get_rule_with_secret(self, trigger_id: str) -> tuple[TriggerRule, str] | None:
        with self._lock:
            row = self._store.fetchone("SELECT * FROM trigger_rules WHERE trigger_id = ?", (trigger_id,))
            if row is None:
                return None
            return self._row_to_rule(row), self._open_secret(str(row["secret_enc_json"]))

    def list_rules(self, *, workspace_id: str | None = None) -> list[TriggerRule]:
        with self._lock:
            if workspace_id is not None:
                rows = self._store.fetchall(
                    "SELECT * FROM trigger_rules WHERE workspace_id = ? ORDER BY created_at DESC",
                    (workspace_id,),
                )
            else:
                rows = self._store.fetchall("SELECT * FROM trigger_rules ORDER BY created_at DESC")
            return [self._row_to_rule(r) for r in rows]

    def delete_rule(self, trigger_id: str) -> bool:
        with self._lock:
            cur = self._store.execute("DELETE FROM trigger_rules WHERE trigger_id = ?", (trigger_id,))
            return cur.rowcount > 0

    def claim_delivery(self, dedup_key: str, trigger_id: str, execution_id: str) -> str | None:
        """Atomically record delivery idempotency key; returns existing execution_id on replay."""
        now = time.time()
        with self._lock:
            cur = self._store.execute(
                """
                INSERT OR IGNORE INTO trigger_dedup (dedup_key, trigger_id, execution_id, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (dedup_key, trigger_id, execution_id, now),
            )
            if cur.rowcount == 1:
                return None
            row = self._store.fetchone(
                "SELECT execution_id FROM trigger_dedup WHERE dedup_key = ?", (dedup_key,)
            )
            return str(row["execution_id"]) if row is not None else execution_id

    def update_delivery_execution(self, dedup_key: str, execution_id: str) -> None:
        with self._lock:
            self._store.execute(
                "UPDATE trigger_dedup SET execution_id = ? WHERE dedup_key = ?",
                (execution_id, dedup_key),
            )

    def release_delivery(self, dedup_key: str) -> None:
        with self._lock:
            self._store.execute("DELETE FROM trigger_dedup WHERE dedup_key = ?", (dedup_key,))

    @staticmethod
    def _row_to_dlq(row: Any) -> TriggerDLQRecord:
        return TriggerDLQRecord(
            dlq_id=str(row["dlq_id"]),
            trigger_id=str(row["trigger_id"]),
            workspace_id=str(row["workspace_id"] or "default"),
            source=str(row["source"]),
            event_type=str(row["event_type"]),
            payload=json.loads(str(row["payload_json"] or "{}")),
            headers=json.loads(str(row["headers_json"] or "{}")),
            error=str(row["error"]),
            status=str(row["status"]),
            replay_count=int(row["replay_count"] or 0),
            replayed_execution_id=str(row["replayed_execution_id"]) if row["replayed_execution_id"] else None,
            created_at=float(row["created_at"] or 0.0),
            updated_at=float(row["updated_at"] or 0.0),
        )

    def enqueue_dlq(
        self,
        *,
        trigger_id: str,
        workspace_id: str,
        source: str,
        event_type: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        error: str,
    ) -> TriggerDLQRecord:
        dlq_id = f"tdlq_{uuid.uuid4().hex[:14]}"
        now = time.time()
        safe_headers = _sanitize_trigger_headers(headers)
        safe_payload = _sanitize_dlq_payload(payload or {})
        with self._lock:
            self._store.execute(
                """
                INSERT INTO trigger_dlq (
                    dlq_id, trigger_id, workspace_id, source, event_type,
                    payload_json, headers_json, error, status, replay_count,
                    replayed_execution_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, NULL, ?, ?)
                """,
                (
                    dlq_id,
                    trigger_id,
                    workspace_id,
                    source,
                    event_type,
                    json.dumps(safe_payload, ensure_ascii=False, default=str),
                    json.dumps(safe_headers, ensure_ascii=False),
                    str(error)[:1000],
                    now,
                    now,
                ),
            )
            stale = self._store.fetchall(
                "SELECT dlq_id FROM trigger_dlq WHERE workspace_id = ? ORDER BY created_at DESC LIMIT 200 OFFSET ?",
                (workspace_id, _MAX_DLQ_PER_WORKSPACE),
            )
            for srow in stale:
                self._store.execute("DELETE FROM trigger_dlq WHERE dlq_id = ?", (srow["dlq_id"],))
        return TriggerDLQRecord(
            dlq_id=dlq_id,
            trigger_id=trigger_id,
            workspace_id=workspace_id,
            source=source,
            event_type=event_type,
            payload=dict(safe_payload) if isinstance(safe_payload, dict) else {"value": safe_payload},
            headers=safe_headers,
            error=str(error)[:1000],
            status="pending",
            created_at=now,
            updated_at=now,
        )

    def get_dlq(self, dlq_id: str) -> TriggerDLQRecord | None:
        with self._lock:
            row = self._store.fetchone("SELECT * FROM trigger_dlq WHERE dlq_id = ?", (dlq_id,))
            return self._row_to_dlq(row) if row is not None else None

    def list_dlq(
        self,
        *,
        workspace_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[TriggerDLQRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM trigger_dlq {where} ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._store.fetchall(sql, tuple(params))
        return [self._row_to_dlq(r) for r in rows]

    def claim_dlq_for_replay(self, dlq_id: str) -> TriggerDLQRecord | None:
        now = time.time()
        with self._lock:
            with self._store.transaction():
                cur = self._store.execute(
                    """
                    UPDATE trigger_dlq
                    SET status = 'replaying', updated_at = ?
                    WHERE dlq_id = ? AND status = 'pending'
                    """,
                    (now, dlq_id),
                )
                if int(cur.rowcount or 0) != 1:
                    return None
                row = self._store.fetchone("SELECT * FROM trigger_dlq WHERE dlq_id = ?", (dlq_id,))
                return self._row_to_dlq(row) if row is not None else None

    def release_dlq_claim(self, dlq_id: str, error: str | None = None) -> TriggerDLQRecord | None:
        now = time.time()
        with self._lock:
            if error is not None:
                self._store.execute(
                    "UPDATE trigger_dlq SET status = 'pending', error = ?, updated_at = ? WHERE dlq_id = ?",
                    (str(error)[:1000], now, dlq_id),
                )
            else:
                self._store.execute(
                    "UPDATE trigger_dlq SET status = 'pending', updated_at = ? WHERE dlq_id = ?",
                    (now, dlq_id),
                )
            row = self._store.fetchone("SELECT * FROM trigger_dlq WHERE dlq_id = ?", (dlq_id,))
            return self._row_to_dlq(row) if row is not None else None

    def mark_dlq_replayed(self, dlq_id: str, target_exec_id: str) -> TriggerDLQRecord | None:
        now = time.time()
        with self._lock:
            self._store.execute(
                """
                UPDATE trigger_dlq
                SET status = 'replayed', replay_count = replay_count + 1,
                    replayed_execution_id = ?, updated_at = ?
                WHERE dlq_id = ?
                """,
                (target_exec_id, now, dlq_id),
            )
            row = self._store.fetchone("SELECT * FROM trigger_dlq WHERE dlq_id = ?", (dlq_id,))
            return self._row_to_dlq(row) if row is not None else None


def _lookup_dotted(obj: Any, dotted_key: str) -> Any:
    cur = obj
    for part in dotted_key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return _MISSING
        cur = cur[part]
    return cur


_MISSING = object()


class InboundTriggerRouter:
    """Signature-verified webhook receiver routing matched events to WorkflowEngine."""

    def __init__(self, store: TriggerRuleStore) -> None:
        self.store = store

    async def _dispatch_rule_target(
        self,
        rule: TriggerRule,
        *,
        incoming_event: str,
        payload: dict[str, Any],
        planned_exec_id: str,
        engine=None,
        swarm_orchestrator=None,
        swarm_executor=None,
    ) -> TriggerDispatchResult:
        if rule.target_type == "swarm":
            from openprogram.runtime import conversation_link

            tcfg = rule.target_config if isinstance(rule.target_config, dict) else {}
            tcfg = _validate_swarm_target_config(tcfg)
            project_id = str(tcfg.get("project_id") or rule.workflow_name or "default")
            raw_tasks = tcfg.get("tasks") if isinstance(tcfg.get("tasks"), list) else None
            if raw_tasks:
                specs = [
                    {
                        "task_id": str(item.get("task_id") or f"t_{idx + 1}"),
                        "title": str(item.get("title") or f"Trigger task {idx + 1}"),
                        "prompt": str(item.get("prompt") or json.dumps(payload, ensure_ascii=False, default=str)),
                        "role": str(item.get("role") or "implementer"),
                        "depends_on": [str(d) for d in (item.get("depends_on") or ())],
                    }
                    for idx, item in enumerate(raw_tasks)
                    if isinstance(item, dict)
                ]
            else:
                specs = [
                    {
                        "task_id": f"trg_{planned_exec_id}",
                        "title": f"Handle {rule.source}:{incoming_event}",
                        "prompt": json.dumps(
                            {
                                "trigger_id": rule.trigger_id,
                                "source": rule.source,
                                "event_type": incoming_event,
                                "event": payload,
                            },
                            ensure_ascii=False,
                            default=str,
                        ),
                    }
                ]
            swarm_id = await conversation_link.dispatch_trigger_swarm(
                project_id=project_id,
                session_id=scoped_session_id("trigger", rule.trigger_id),
                workspace_id=rule.workspace_id,
                tasks=specs,
                max_concurrency=max(1, int(tcfg.get("max_concurrency", 2))),
                total_budget_usd=float(tcfg["budget_usd"]) if tcfg.get("budget_usd") is not None else None,
                swarm_orchestrator=swarm_orchestrator,
                swarm_executor=swarm_executor,
            )
            return TriggerDispatchResult(
                matched=True,
                trigger_id=rule.trigger_id,
                deduplicated=False,
                execution_id=swarm_id,
                target_type="swarm",
                swarm_id=swarm_id,
            )

        if engine is None:
            raise RuntimeError("trigger router requires a workflow engine instance")
        run_rec = await engine.start(
            rule.workflow_name,
            input_data={
                "trigger_id": rule.trigger_id,
                "source": rule.source,
                "event_type": incoming_event,
                "event": payload,
            },
            execution_id=planned_exec_id,
            session_id=scoped_session_id("trigger", rule.trigger_id),
            workspace_id=rule.workspace_id,
        )
        return TriggerDispatchResult(
            matched=True,
            trigger_id=rule.trigger_id,
            deduplicated=False,
            execution_id=run_rec.execution_id,
            target_type="workflow",
        )

    async def verify_and_dispatch(
        self,
        trigger_id: str,
        *,
        headers: dict[str, str],
        body: bytes,
        engine=None,
        swarm_orchestrator=None,
        swarm_executor=None,
        now: float | None = None,
    ) -> TriggerDispatchResult:
        found = await asyncio.to_thread(self.store.get_rule_with_secret, trigger_id)
        if found is None:
            raise KeyError(f"unknown trigger: {trigger_id}")
        rule, secret = found
        if not rule.enabled:
            return TriggerDispatchResult(
                matched=False,
                trigger_id=trigger_id,
                reason="disabled",
                target_type=rule.target_type,
            )

        ok, err = verify_provider_signature(rule.source, secret, headers, body, now=now)
        if not ok:
            raise PermissionError(err or "invalid trigger signature")

        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except ValueError:
            payload = {"raw_text": body.decode("utf-8", errors="replace")}
        if not isinstance(payload, dict):
            payload = {"value": payload}

        lowered = {str(k).lower(): str(v) for k, v in headers.items()}
        incoming_event = str(
            lowered.get("x-github-event")
            or lowered.get("x-linear-event")
            or lowered.get("x-openprogram-event")
            or payload.get("type")
            or (payload.get("event", {}).get("type") if isinstance(payload.get("event"), dict) else "")
            or "*"
        )
        if rule.event_type != "*" and not fnmatch.fnmatch(incoming_event, rule.event_type):
            return TriggerDispatchResult(
                matched=False,
                trigger_id=trigger_id,
                reason=f"event_type {incoming_event!r} did not match {rule.event_type!r}",
                target_type=rule.target_type,
            )

        for key, expected in rule.filter_expr.items():
            actual = _lookup_dotted(payload, str(key))
            if actual is _MISSING or actual != expected:
                return TriggerDispatchResult(
                    matched=False,
                    trigger_id=trigger_id,
                    reason=f"filter mismatch for {key!r}",
                    target_type=rule.target_type,
                )

        delivery_hdr = (
            lowered.get("x-github-delivery")
            or lowered.get("x-openprogram-delivery-id")
            or lowered.get("linear-delivery")
            or payload.get("event_id")
        )
        planned_exec_id = f"wftrg_{uuid.uuid4().hex[:14]}"
        if delivery_hdr:
            dedup_key = f"{trigger_id}:{delivery_hdr}"
        else:
            sig_part = (
                lowered.get("x-hub-signature-256")
                or lowered.get("x-openprogram-signature-256")
                or lowered.get("x-slack-signature")
                or lowered.get("linear-signature")
                or ""
            )
            digest = hashlib.sha256(body + b":" + sig_part.encode("utf-8")).hexdigest()[:32]
            dedup_key = f"{trigger_id}:digest:{digest}"
        existing_exec = await asyncio.to_thread(self.store.claim_delivery, dedup_key, trigger_id, planned_exec_id)
        if existing_exec is not None:
            return TriggerDispatchResult(
                matched=True,
                trigger_id=trigger_id,
                deduplicated=True,
                execution_id=existing_exec,
                target_type=rule.target_type,
                swarm_id=existing_exec if rule.target_type == "swarm" else None,
            )

        try:
            res = await self._dispatch_rule_target(
                rule,
                incoming_event=incoming_event,
                payload=payload,
                planned_exec_id=planned_exec_id,
                engine=engine,
                swarm_orchestrator=swarm_orchestrator,
                swarm_executor=swarm_executor,
            )
            if res.execution_id and res.execution_id != planned_exec_id:
                await asyncio.to_thread(self.store.update_delivery_execution, dedup_key, res.execution_id)
            return res
        except Exception as exc:
            await asyncio.to_thread(self.store.release_delivery, dedup_key)
            dlq = await asyncio.to_thread(
                self.store.enqueue_dlq,
                trigger_id=rule.trigger_id,
                workspace_id=rule.workspace_id,
                source=rule.source,
                event_type=incoming_event,
                payload=payload,
                headers=headers,
                error=f"{type(exc).__name__}: {exc}",
            )
            return TriggerDispatchResult(
                matched=True,
                trigger_id=rule.trigger_id,
                deduplicated=False,
                execution_id=None,
                reason=f"dlq_captured:{type(exc).__name__}: {exc}",
                target_type=rule.target_type,
                dlq_id=dlq.dlq_id,
            )

    async def replay_dlq(
        self,
        dlq_id: str,
        *,
        engine=None,
        swarm_orchestrator=None,
        swarm_executor=None,
    ) -> TriggerDispatchResult:
        existing = await asyncio.to_thread(self.store.get_dlq, dlq_id)
        if existing is None:
            raise KeyError(f"unknown trigger DLQ item: {dlq_id}")
        dlq = await asyncio.to_thread(self.store.claim_dlq_for_replay, dlq_id)
        if dlq is None:
            raise ValueError(f"trigger DLQ item {dlq_id!r} is not pending (already replayed or in progress)")
        found = await asyncio.to_thread(self.store.get_rule_with_secret, dlq.trigger_id)
        if found is None:
            await asyncio.to_thread(self.store.release_dlq_claim, dlq_id, f"unknown trigger: {dlq.trigger_id}")
            raise KeyError(f"unknown trigger for DLQ item: {dlq.trigger_id}")
        rule, _ = found
        planned_exec_id = f"wftrgr_{uuid.uuid4().hex[:13]}"
        try:
            res = await self._dispatch_rule_target(
                rule,
                incoming_event=dlq.event_type,
                payload=dlq.payload,
                planned_exec_id=planned_exec_id,
                engine=engine,
                swarm_orchestrator=swarm_orchestrator,
                swarm_executor=swarm_executor,
            )
        except Exception as exc:
            await asyncio.to_thread(self.store.release_dlq_claim, dlq_id, f"{type(exc).__name__}: {exc}")
            raise
        await asyncio.to_thread(
            self.store.mark_dlq_replayed,
            dlq_id,
            str(res.execution_id or res.swarm_id or ""),
        )
        return TriggerDispatchResult(
            matched=res.matched,
            trigger_id=res.trigger_id,
            deduplicated=False,
            execution_id=res.execution_id,
            target_type=res.target_type,
            swarm_id=res.swarm_id,
            dlq_id=dlq_id,
        )


_TRIGGER_LOCK = threading.Lock()
_DEFAULT_TRIGGER_STORE: TriggerRuleStore | None = None


def get_trigger_store() -> TriggerRuleStore:
    from openprogram.state.paths import get_state_dir

    global _DEFAULT_TRIGGER_STORE
    with _TRIGGER_LOCK:
        if _DEFAULT_TRIGGER_STORE is None:
            sd = get_state_dir()
            _DEFAULT_TRIGGER_STORE = TriggerRuleStore(sd / "webhooks" / "webhooks.db", state_dir=sd)
        return _DEFAULT_TRIGGER_STORE


def reset_trigger_store() -> None:
    global _DEFAULT_TRIGGER_STORE
    with _TRIGGER_LOCK:
        st = _DEFAULT_TRIGGER_STORE
        _DEFAULT_TRIGGER_STORE = None
    if st is not None:
        st.close()


__all__ = [
    "InboundTriggerRouter",
    "TriggerDLQRecord",
    "TriggerDispatchResult",
    "TriggerRule",
    "TriggerRuleStore",
    "get_trigger_store",
    "reset_trigger_store",
]
