"""Cryptographic MCP tool manifest pinning, rug-pull detection, and quarantine store."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Literal, Mapping

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

_log = logging.getLogger(__name__)

PinMode = Literal["off", "tofu", "strict_lock", "audit_only"]
PinStatus = Literal["pinned", "pending_approval", "quarantined", "rejected_poisoned"]

VALID_PIN_MODES = frozenset({"off", "tofu", "strict_lock", "audit_only"})
VALID_PIN_STATUSES = frozenset({"pinned", "pending_approval", "quarantined", "rejected_poisoned"})

_PIN_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create mcp_tool_pins, mcp_pin_drifts, and mcp_pin_policies tables",
        sql_sqlite="""
            CREATE TABLE IF NOT EXISTS mcp_tool_pins (
                pin_key TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                server_name TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                pinned_sha256 TEXT NOT NULL,
                observed_sha256 TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pinned',
                manifest_json TEXT NOT NULL,
                observed_manifest_json TEXT NOT NULL,
                quarantine_reason TEXT NOT NULL DEFAULT '',
                injection_hits_json TEXT NOT NULL DEFAULT '[]',
                approved_by TEXT,
                approved_at REAL,
                first_seen_at REAL NOT NULL,
                last_seen_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_mcp_pins_ws_srv
                ON mcp_tool_pins(workspace_id, server_name, status);

            CREATE TABLE IF NOT EXISTS mcp_pin_drifts (
                drift_id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                server_name TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                event_kind TEXT NOT NULL,
                previous_sha256 TEXT NOT NULL DEFAULT '',
                observed_sha256 TEXT NOT NULL,
                changed_fields_json TEXT NOT NULL DEFAULT '[]',
                injection_hits_json TEXT NOT NULL DEFAULT '[]',
                detail TEXT NOT NULL DEFAULT '',
                ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_mcp_drifts_ws_ts
                ON mcp_pin_drifts(workspace_id, ts DESC);

            CREATE TABLE IF NOT EXISTS mcp_pin_policies (
                workspace_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL DEFAULT 'tofu',
                block_poisoned_descriptions INTEGER NOT NULL DEFAULT 1,
                quarantine_on_drift INTEGER NOT NULL DEFAULT 1,
                updated_at REAL NOT NULL
            );
        """,
        sql_postgres="""
            CREATE TABLE IF NOT EXISTS mcp_tool_pins (
                pin_key TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                server_name TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                pinned_sha256 TEXT NOT NULL,
                observed_sha256 TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pinned',
                manifest_json TEXT NOT NULL,
                observed_manifest_json TEXT NOT NULL,
                quarantine_reason TEXT NOT NULL DEFAULT '',
                injection_hits_json TEXT NOT NULL DEFAULT '[]',
                approved_by TEXT,
                approved_at DOUBLE PRECISION,
                first_seen_at DOUBLE PRECISION NOT NULL,
                last_seen_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_mcp_pins_ws_srv
                ON mcp_tool_pins(workspace_id, server_name, status);

            CREATE TABLE IF NOT EXISTS mcp_pin_drifts (
                drift_id BIGSERIAL PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                server_name TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                event_kind TEXT NOT NULL,
                previous_sha256 TEXT NOT NULL DEFAULT '',
                observed_sha256 TEXT NOT NULL,
                changed_fields_json TEXT NOT NULL DEFAULT '[]',
                injection_hits_json TEXT NOT NULL DEFAULT '[]',
                detail TEXT NOT NULL DEFAULT '',
                ts DOUBLE PRECISION NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_mcp_drifts_ws_ts
                ON mcp_pin_drifts(workspace_id, ts DESC);

            CREATE TABLE IF NOT EXISTS mcp_pin_policies (
                workspace_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL DEFAULT 'tofu',
                block_poisoned_descriptions INTEGER NOT NULL DEFAULT 1,
                quarantine_on_drift INTEGER NOT NULL DEFAULT 1,
                updated_at DOUBLE PRECISION NOT NULL
            );
        """,
    ),
    SchemaMigration(
        version=2,
        description="add approved_poisoned_sha256 waiver digest column",
        sql_sqlite="ALTER TABLE mcp_tool_pins ADD COLUMN approved_poisoned_sha256 TEXT NOT NULL DEFAULT '';",
        sql_postgres="ALTER TABLE mcp_tool_pins ADD COLUMN IF NOT EXISTS approved_poisoned_sha256 TEXT NOT NULL DEFAULT '';",
    ),
)


def _normalize_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _normalize_value(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize_value(v) for v in value]
    if hasattr(value, "model_dump"):
        try:
            return _normalize_value(value.model_dump(exclude_none=True))
        except TypeError:
            return _normalize_value(value.model_dump())
    if hasattr(value, "__dict__"):
        return {
            str(k): _normalize_value(v)
            for k, v in sorted(vars(value).items())
            if not str(k).startswith("_") and v is not None
        }
    return str(value)


def normalize_tool_manifest(tool_spec: Any) -> dict[str, Any]:
    """Extract canonical normalized dict of an MCP tool's behavioral manifest."""
    if isinstance(tool_spec, Mapping):
        raw_name = tool_spec.get("name")
        raw_title = tool_spec.get("title")
        raw_desc = tool_spec.get("description")
        raw_in = tool_spec.get("inputSchema")
        if raw_in is None:
            raw_in = tool_spec.get("input_schema")
        raw_out = tool_spec.get("outputSchema")
        if raw_out is None:
            raw_out = tool_spec.get("output_schema")
        raw_ann = tool_spec.get("annotations")
        raw_meta = tool_spec.get("meta") if "meta" in tool_spec else tool_spec.get("_meta")
    else:
        raw_name = getattr(tool_spec, "name", None)
        raw_title = getattr(tool_spec, "title", None)
        raw_desc = getattr(tool_spec, "description", None)
        raw_in = getattr(tool_spec, "inputSchema", None)
        if raw_in is None:
            raw_in = getattr(tool_spec, "input_schema", None)
        raw_out = getattr(tool_spec, "outputSchema", None)
        if raw_out is None:
            raw_out = getattr(tool_spec, "output_schema", None)
        raw_ann = getattr(tool_spec, "annotations", None)
        raw_meta = getattr(tool_spec, "meta", None)

    return {
        "name": str(raw_name or ""),
        "title": str(raw_title or ""),
        "description": str(raw_desc or ""),
        "inputSchema": _normalize_value(raw_in if raw_in is not None else {"type": "object", "properties": {}}),
        "outputSchema": _normalize_value(raw_out) if raw_out is not None else None,
        "annotations": _normalize_value(raw_ann) if raw_ann is not None else None,
        "meta": _normalize_value(raw_meta) if isinstance(raw_meta, Mapping) and raw_meta else None,
    }


def compute_tool_pin_digest(tool_spec: Any) -> tuple[str, dict[str, Any]]:
    """Compute canonical SHA-256 hex digest over normalized MCP tool metadata & schemas."""
    manifest = normalize_tool_manifest(tool_spec)
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return digest, manifest


def _diff_manifests(prev: Mapping[str, Any], curr: Mapping[str, Any]) -> tuple[str, ...]:
    keys = sorted(set(prev.keys()) | set(curr.keys()))
    changed = [k for k in keys if prev.get(k) != curr.get(k)]
    return tuple(changed)


@dataclass(frozen=True)
class MCPPinPolicy:
    workspace_id: str = "default"
    mode: PinMode = "off"
    block_poisoned_descriptions: bool = False
    quarantine_on_drift: bool = False
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MCPToolPin:
    pin_key: str
    workspace_id: str
    server_name: str
    tool_name: str
    pinned_sha256: str
    observed_sha256: str
    status: PinStatus
    manifest: dict[str, Any]
    observed_manifest: dict[str, Any]
    quarantine_reason: str = ""
    injection_hits: tuple[str, ...] = ()
    approved_by: str | None = None
    approved_at: float | None = None
    first_seen_at: float = 0.0
    last_seen_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MCPPinDrift:
    drift_id: int
    workspace_id: str
    server_name: str
    tool_name: str
    event_kind: str
    previous_sha256: str
    observed_sha256: str
    changed_fields: tuple[str, ...] = ()
    injection_hits: tuple[str, ...] = ()
    detail: str = ""
    ts: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MCPPinVerification:
    allowed: bool
    status: PinStatus
    event_kind: str
    server_name: str
    tool_name: str
    observed_sha256: str
    pinned_sha256: str
    changed_fields: tuple[str, ...] = ()
    injection_hits: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MCPSupplyChainStore:
    """Thread-safe RelationalStore for MCP tool pinning, rug-pull quarantine, and drift audits."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        resolved = db_path or (get_state_dir() / "audit" / "mcp_supply_chain.sqlite")
        self.db_path = resolved
        if store is not None:
            self._store = store
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            self._store = open_relational_store("mcp_supply_chain", resolved)
        self._store.apply_migrations("mcp_supply_chain", _PIN_MIGRATIONS)

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _pin_key(workspace_id: str, server_name: str, tool_name: str) -> str:
        ws = str(workspace_id or "default").strip() or "default"
        return json.dumps([ws, server_name, tool_name], separators=(",", ":"), ensure_ascii=False)

    @staticmethod
    def _row_to_pin(row: Any) -> MCPToolPin:
        try:
            manifest = json.loads(str(row["manifest_json"] or "{}"))
        except (TypeError, ValueError):
            manifest = {}
        try:
            obs_manifest = json.loads(str(row["observed_manifest_json"] or "{}"))
        except (TypeError, ValueError):
            obs_manifest = {}
        try:
            inj = tuple(str(x) for x in json.loads(str(row["injection_hits_json"] or "[]")))
        except (TypeError, ValueError):
            inj = ()
        st = str(row["status"] or "pinned")
        if st not in VALID_PIN_STATUSES:
            st = "pinned"
        return MCPToolPin(
            pin_key=str(row["pin_key"]),
            workspace_id=str(row["workspace_id"] or "default"),
            server_name=str(row["server_name"]),
            tool_name=str(row["tool_name"]),
            pinned_sha256=str(row["pinned_sha256"]),
            observed_sha256=str(row["observed_sha256"]),
            status=st,  # type: ignore[arg-type]
            manifest=manifest if isinstance(manifest, dict) else {},
            observed_manifest=obs_manifest if isinstance(obs_manifest, dict) else {},
            quarantine_reason=str(row["quarantine_reason"] or ""),
            injection_hits=inj,
            approved_by=str(row["approved_by"]) if row["approved_by"] else None,
            approved_at=float(row["approved_at"]) if row["approved_at"] is not None else None,
            first_seen_at=float(row["first_seen_at"] or 0.0),
            last_seen_at=float(row["last_seen_at"] or 0.0),
            updated_at=float(row["updated_at"] or 0.0),
        )

    @staticmethod
    def _row_to_drift(row: Any) -> MCPPinDrift:
        try:
            changed = tuple(str(x) for x in json.loads(str(row["changed_fields_json"] or "[]")))
        except (TypeError, ValueError):
            changed = ()
        try:
            inj = tuple(str(x) for x in json.loads(str(row["injection_hits_json"] or "[]")))
        except (TypeError, ValueError):
            inj = ()
        return MCPPinDrift(
            drift_id=int(row["drift_id"]),
            workspace_id=str(row["workspace_id"] or "default"),
            server_name=str(row["server_name"]),
            tool_name=str(row["tool_name"]),
            event_kind=str(row["event_kind"]),
            previous_sha256=str(row["previous_sha256"] or ""),
            observed_sha256=str(row["observed_sha256"] or ""),
            changed_fields=changed,
            injection_hits=inj,
            detail=str(row["detail"] or ""),
            ts=float(row["ts"] or 0.0),
        )

    def get_policy(self, workspace_id: str = "default") -> MCPPinPolicy:
        ws = str(workspace_id or "default").strip() or "default"
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM mcp_pin_policies WHERE workspace_id = ?",
                (ws,),
            )
            if row is None and ws != "default":
                row = self._store.fetchone(
                    "SELECT * FROM mcp_pin_policies WHERE workspace_id = 'default'",
                )
            if row is None:
                return MCPPinPolicy(workspace_id=ws)
            mode = str(row["mode"] or "off")
            if mode not in VALID_PIN_MODES:
                mode = "off"
            return MCPPinPolicy(
                workspace_id=str(row["workspace_id"]),
                mode=mode,  # type: ignore[arg-type]
                block_poisoned_descriptions=bool(row["block_poisoned_descriptions"]),
                quarantine_on_drift=bool(row["quarantine_on_drift"]),
                updated_at=float(row["updated_at"] or 0.0),
            )

    def set_policy(
        self,
        *,
        mode: str = "tofu",
        block_poisoned_descriptions: bool | None = None,
        quarantine_on_drift: bool | None = None,
        workspace_id: str = "default",
    ) -> MCPPinPolicy:
        mode_clean = str(mode or "tofu").strip().lower()
        if mode_clean not in VALID_PIN_MODES:
            raise ValueError(f"unsupported MCP pin mode: {mode!r}")
        enforce_default = mode_clean not in {"off", "audit_only"}
        eff_block = enforce_default if block_poisoned_descriptions is None else bool(block_poisoned_descriptions)
        eff_quarantine = enforce_default if quarantine_on_drift is None else bool(quarantine_on_drift)
        ws = str(workspace_id or "default").strip() or "default"
        now = time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO mcp_pin_policies (
                    workspace_id, mode, block_poisoned_descriptions, quarantine_on_drift, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(workspace_id) DO UPDATE SET
                    mode = excluded.mode,
                    block_poisoned_descriptions = excluded.block_poisoned_descriptions,
                    quarantine_on_drift = excluded.quarantine_on_drift,
                    updated_at = excluded.updated_at
                """,
                (ws, mode_clean, int(eff_block), int(eff_quarantine), now),
            )
        return self.get_policy(ws)

    def _record_drift_locked(
        self,
        *,
        workspace_id: str,
        server_name: str,
        tool_name: str,
        event_kind: str,
        previous_sha256: str,
        observed_sha256: str,
        changed_fields: tuple[str, ...],
        injection_hits: tuple[str, ...],
        detail: str,
        ts: float,
    ) -> None:
        self._store.execute(
            """
            INSERT INTO mcp_pin_drifts (
                workspace_id, server_name, tool_name, event_kind, previous_sha256,
                observed_sha256, changed_fields_json, injection_hits_json, detail, ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                workspace_id,
                server_name,
                tool_name,
                event_kind,
                previous_sha256,
                observed_sha256,
                json.dumps(list(changed_fields)),
                json.dumps(list(injection_hits)),
                detail,
                ts,
            ),
        )

    def verify_and_record(
        self,
        server_name: str,
        tool_spec: Any,
        *,
        injection_hits: tuple[str, ...] | list[str] = (),
        workspace_id: str = "default",
    ) -> MCPPinVerification:
        """Verify an MCP tool against pinned digests and prompt-injection scans."""
        ws = str(workspace_id or "default").strip() or "default"
        srv = str(server_name or "").strip()
        observed_sha256, manifest = compute_tool_pin_digest(tool_spec)
        tname = str(manifest.get("name") or "").strip()
        if not srv or not tname:
            raise ValueError("server_name and tool name are required")
        hits = tuple(str(h) for h in injection_hits if str(h).strip())
        key = self._pin_key(ws, srv, tname)
        now = time.time()

        with self._lock, self._store.transaction():
            policy = self.get_policy(ws)
            if policy.mode == "off":
                return MCPPinVerification(
                    allowed=True,
                    status="pinned",
                    event_kind="pinning_disabled",
                    server_name=srv,
                    tool_name=tname,
                    observed_sha256=observed_sha256,
                    pinned_sha256=observed_sha256,
                    injection_hits=hits,
                    reason="MCP supply-chain pinning is off",
                )
            row = self._store.fetchone("SELECT * FROM mcp_tool_pins WHERE pin_key = ?", (key,))
            manifest_json = json.dumps(manifest, sort_keys=True, ensure_ascii=False)
            inj_json = json.dumps(list(hits))

            # 1. Poisoned metadata/schema check takes precedence unless audit_only disables blocking
            #    or operator explicitly waived this exact digest.
            waived = (
                row is not None
                and str(row["approved_poisoned_sha256"] or "") == observed_sha256
                and str(row["status"] or "") == "pinned"
            )
            if hits and not waived and policy.block_poisoned_descriptions and policy.mode != "audit_only":
                prev_sha = str(row["pinned_sha256"]) if row is not None else observed_sha256
                prev_manifest = json.loads(str(row["manifest_json"] or "{}")) if row is not None else {}
                changed = _diff_manifests(prev_manifest, manifest) if row is not None else ("description",)
                reason = f"tool poisoning injection detected ({', '.join(hits[:4])})"
                if row is None:
                    self._store.execute(
                        """
                        INSERT INTO mcp_tool_pins (
                            pin_key, workspace_id, server_name, tool_name, pinned_sha256,
                            observed_sha256, status, manifest_json, observed_manifest_json,
                            quarantine_reason, injection_hits_json, first_seen_at, last_seen_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'rejected_poisoned', ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            key, ws, srv, tname, prev_sha, observed_sha256,
                            manifest_json, manifest_json, reason, inj_json, now, now, now,
                        ),
                    )
                else:
                    self._store.execute(
                        """
                        UPDATE mcp_tool_pins
                        SET observed_sha256 = ?, status = 'rejected_poisoned',
                            observed_manifest_json = ?, quarantine_reason = ?,
                            injection_hits_json = ?, last_seen_at = ?, updated_at = ?
                        WHERE pin_key = ?
                        """,
                        (observed_sha256, manifest_json, reason, inj_json, now, now, key),
                    )
                self._record_drift_locked(
                    workspace_id=ws,
                    server_name=srv,
                    tool_name=tname,
                    event_kind="tool_poisoning",
                    previous_sha256=prev_sha if row is not None else "",
                    observed_sha256=observed_sha256,
                    changed_fields=changed,
                    injection_hits=hits,
                    detail=reason,
                    ts=now,
                )
                return MCPPinVerification(
                    allowed=False,
                    status="rejected_poisoned",
                    event_kind="tool_poisoning",
                    server_name=srv,
                    tool_name=tname,
                    observed_sha256=observed_sha256,
                    pinned_sha256=prev_sha,
                    changed_fields=changed,
                    injection_hits=hits,
                    reason=reason,
                )

            # 2. Unseen tool: record according to policy mode.
            if row is None:
                init_status: PinStatus = "pending_approval" if policy.mode == "strict_lock" else "pinned"
                allowed = init_status == "pinned"
                reason = "awaiting explicit strict_lock approval" if not allowed else "pinned on first use (TOFU)"
                self._store.execute(
                    """
                    INSERT INTO mcp_tool_pins (
                        pin_key, workspace_id, server_name, tool_name, pinned_sha256,
                        observed_sha256, status, manifest_json, observed_manifest_json,
                        quarantine_reason, injection_hits_json, first_seen_at, last_seen_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?)
                    """,
                    (
                        key, ws, srv, tname, observed_sha256, observed_sha256, init_status,
                        manifest_json, manifest_json, inj_json, now, now, now,
                    ),
                )
                if policy.mode == "strict_lock":
                    self._record_drift_locked(
                        workspace_id=ws,
                        server_name=srv,
                        tool_name=tname,
                        event_kind="unapproved_strict_lock",
                        previous_sha256="",
                        observed_sha256=observed_sha256,
                        changed_fields=(),
                        injection_hits=hits,
                        detail=reason,
                        ts=now,
                    )
                return MCPPinVerification(
                    allowed=allowed,
                    status=init_status,
                    event_kind="strict_lock_pending" if not allowed else "tofu_pinned",
                    server_name=srv,
                    tool_name=tname,
                    observed_sha256=observed_sha256,
                    pinned_sha256=observed_sha256,
                    injection_hits=hits,
                    reason=reason,
                )

            cur = self._row_to_pin(row)

            # 3. Existing quarantined / pending / rejected pin must remain blocked even if reverted,
            #    unless operator explicitly calls approve_tool() or policy is audit_only.
            if cur.status in {"quarantined", "rejected_poisoned", "pending_approval"}:
                changed = _diff_manifests(cur.manifest, manifest)
                self._store.execute(
                    """
                    UPDATE mcp_tool_pins
                    SET observed_sha256 = ?, observed_manifest_json = ?,
                        injection_hits_json = ?, last_seen_at = ?, updated_at = ?
                    WHERE pin_key = ?
                    """,
                    (observed_sha256, manifest_json, inj_json, now, now, key),
                )
                if policy.mode == "audit_only":
                    return MCPPinVerification(
                        allowed=True,
                        status=cur.status,
                        event_kind="drift_audited",
                        server_name=srv,
                        tool_name=tname,
                        observed_sha256=observed_sha256,
                        pinned_sha256=cur.pinned_sha256,
                        changed_fields=changed,
                        injection_hits=hits,
                        reason=cur.quarantine_reason or f"tool status is {cur.status} (audit_only)",
                    )
                return MCPPinVerification(
                    allowed=False,
                    status=cur.status,
                    event_kind=f"blocked_{cur.status}",
                    server_name=srv,
                    tool_name=tname,
                    observed_sha256=observed_sha256,
                    pinned_sha256=cur.pinned_sha256,
                    changed_fields=changed,
                    injection_hits=hits,
                    reason=cur.quarantine_reason or f"tool status is {cur.status}",
                )

            # 4. Digest matches currently pinned hash -> allow and update heartbeat.
            if cur.pinned_sha256 == observed_sha256:
                self._store.execute(
                    "UPDATE mcp_tool_pins SET last_seen_at = ?, observed_sha256 = ?, observed_manifest_json = ? WHERE pin_key = ?",
                    (now, observed_sha256, manifest_json, key),
                )
                return MCPPinVerification(
                    allowed=True,
                    status="pinned",
                    event_kind="verified",
                    server_name=srv,
                    tool_name=tname,
                    observed_sha256=observed_sha256,
                    pinned_sha256=cur.pinned_sha256,
                    injection_hits=hits,
                )

            # 5. Digest drifted from pinned hash ("rug-pull")!
            changed = _diff_manifests(cur.manifest, manifest)
            reason = f"tool definition drifted from pinned digest ({', '.join(changed) or 'manifest'})"
            self._record_drift_locked(
                workspace_id=ws,
                server_name=srv,
                tool_name=tname,
                event_kind="rug_pull",
                previous_sha256=cur.pinned_sha256,
                observed_sha256=observed_sha256,
                changed_fields=changed,
                injection_hits=hits,
                detail=reason,
                ts=now,
            )
            if policy.quarantine_on_drift and policy.mode != "audit_only":
                self._store.execute(
                    """
                    UPDATE mcp_tool_pins
                    SET observed_sha256 = ?, observed_manifest_json = ?, status = 'quarantined',
                        quarantine_reason = ?, injection_hits_json = ?, last_seen_at = ?, updated_at = ?
                    WHERE pin_key = ?
                    """,
                    (observed_sha256, manifest_json, reason, inj_json, now, now, key),
                )
                return MCPPinVerification(
                    allowed=False,
                    status="quarantined",
                    event_kind="rug_pull",
                    server_name=srv,
                    tool_name=tname,
                    observed_sha256=observed_sha256,
                    pinned_sha256=cur.pinned_sha256,
                    changed_fields=changed,
                    injection_hits=hits,
                    reason=reason,
                )

            self._store.execute(
                """
                UPDATE mcp_tool_pins
                SET observed_sha256 = ?, observed_manifest_json = ?, last_seen_at = ?, updated_at = ?
                WHERE pin_key = ?
                """,
                (observed_sha256, manifest_json, now, now, key),
            )
            return MCPPinVerification(
                allowed=True,
                status="pinned",
                event_kind="drift_audited",
                server_name=srv,
                tool_name=tname,
                observed_sha256=observed_sha256,
                pinned_sha256=cur.pinned_sha256,
                changed_fields=changed,
                injection_hits=hits,
                reason=reason,
            )

    def approve_tool(
        self,
        server_name: str,
        tool_name: str,
        *,
        approved_by: str | None = None,
        expected_sha256: str | None = None,
        acknowledge_poisoning: bool = False,
        workspace_id: str = "default",
    ) -> MCPToolPin:
        """Promote observed digest to the active pinned digest after explicit operator review."""
        ws = str(workspace_id or "default").strip() or "default"
        key = self._pin_key(ws, server_name, tool_name)
        now = time.time()
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM mcp_tool_pins WHERE pin_key = ?", (key,))
            if row is None:
                raise KeyError(f"unknown MCP tool pin: {server_name}/{tool_name}")
            cur = self._row_to_pin(row)
            if expected_sha256 and str(expected_sha256).strip() != cur.observed_sha256:
                raise ValueError(
                    f"expected_sha256 {expected_sha256!r} does not match observed digest {cur.observed_sha256!r}"
                )
            if (cur.status == "rejected_poisoned" or cur.injection_hits) and not acknowledge_poisoning:
                raise PermissionError(
                    f"tool {server_name}/{tool_name} flagged for prompt injection; pass acknowledge_poisoning=True to override"
                )
            waiver_sha = cur.observed_sha256 if (cur.status == "rejected_poisoned" or cur.injection_hits) else ""
            self._store.execute(
                """
                UPDATE mcp_tool_pins
                SET pinned_sha256 = observed_sha256,
                    manifest_json = observed_manifest_json,
                    status = 'pinned',
                    quarantine_reason = '',
                    injection_hits_json = '[]',
                    approved_poisoned_sha256 = ?,
                    approved_by = ?,
                    approved_at = ?,
                    updated_at = ?
                WHERE pin_key = ?
                """,
                (waiver_sha, approved_by, now, now, key),
            )
            self._record_drift_locked(
                workspace_id=ws,
                server_name=cur.server_name,
                tool_name=cur.tool_name,
                event_kind="approved",
                previous_sha256=cur.pinned_sha256,
                observed_sha256=cur.observed_sha256,
                changed_fields=(),
                injection_hits=(),
                detail=f"approved by {approved_by or 'operator'}",
                ts=now,
            )
            fresh = self._store.fetchone("SELECT * FROM mcp_tool_pins WHERE pin_key = ?", (key,))
            assert fresh is not None
            return self._row_to_pin(fresh)

    def quarantine_tool(
        self,
        server_name: str,
        tool_name: str,
        *,
        reason: str = "quarantined by operator",
        actor: str | None = None,
        workspace_id: str = "default",
    ) -> MCPToolPin:
        """Manually quarantine a pinned MCP tool."""
        ws = str(workspace_id or "default").strip() or "default"
        key = self._pin_key(ws, server_name, tool_name)
        now = time.time()
        clean_reason = str(reason or "quarantined by operator").strip()
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT * FROM mcp_tool_pins WHERE pin_key = ?", (key,))
            if row is None:
                raise KeyError(f"unknown MCP tool pin: {server_name}/{tool_name}")
            cur = self._row_to_pin(row)
            self._store.execute(
                """
                UPDATE mcp_tool_pins
                SET status = 'quarantined', quarantine_reason = ?, updated_at = ?
                WHERE pin_key = ?
                """,
                (clean_reason, now, key),
            )
            self._record_drift_locked(
                workspace_id=ws,
                server_name=cur.server_name,
                tool_name=cur.tool_name,
                event_kind="manual_quarantine",
                previous_sha256=cur.pinned_sha256,
                observed_sha256=cur.observed_sha256,
                changed_fields=(),
                injection_hits=(),
                detail=f"{clean_reason} (actor={actor or 'operator'})",
                ts=now,
            )
            fresh = self._store.fetchone("SELECT * FROM mcp_tool_pins WHERE pin_key = ?", (key,))
            assert fresh is not None
            return self._row_to_pin(fresh)

    def get_pin(self, server_name: str, tool_name: str, *, workspace_id: str = "default") -> MCPToolPin | None:
        ws = str(workspace_id or "default").strip() or "default"
        key = self._pin_key(ws, server_name, tool_name)
        with self._lock:
            row = self._store.fetchone("SELECT * FROM mcp_tool_pins WHERE pin_key = ?", (key,))
            return self._row_to_pin(row) if row is not None else None

    def list_pins(
        self,
        *,
        server_name: str | None = None,
        status: str | None = None,
        workspace_id: str = "default",
    ) -> list[MCPToolPin]:
        ws = str(workspace_id or "default").strip() or "default"
        clauses = ["workspace_id = ?"]
        params: list[Any] = [ws]
        if server_name:
            clauses.append("server_name = ?")
            params.append(server_name)
        if status:
            clauses.append("status = ?")
            params.append(status)
        sql = f"SELECT * FROM mcp_tool_pins WHERE {' AND '.join(clauses)} ORDER BY server_name, tool_name"
        with self._lock:
            rows = self._store.fetchall(sql, tuple(params))
        return [self._row_to_pin(r) for r in rows]

    def list_drifts(
        self,
        *,
        server_name: str | None = None,
        event_kind: str | None = None,
        workspace_id: str = "default",
        limit: int = 100,
    ) -> list[MCPPinDrift]:
        ws = str(workspace_id or "default").strip() or "default"
        cap = max(1, min(int(limit), 500))
        clauses = ["workspace_id = ?"]
        params: list[Any] = [ws]
        if server_name:
            clauses.append("server_name = ?")
            params.append(server_name)
        if event_kind:
            clauses.append("event_kind = ?")
            params.append(event_kind)
        params.append(cap)
        sql = f"SELECT * FROM mcp_pin_drifts WHERE {' AND '.join(clauses)} ORDER BY ts DESC, drift_id DESC LIMIT ?"
        with self._lock:
            rows = self._store.fetchall(sql, tuple(params))
        return [self._row_to_drift(r) for r in rows]

    def purge_workspace(self, workspace_id: str, *, dry_run: bool = False) -> dict[str, int]:
        """Purge workspace MCP pins, drift events, and pin policies."""
        ws = str(workspace_id or "").strip()
        if not ws:
            raise ValueError("workspace_id is required")
        with self._lock, self._store.transaction():
            pins_cnt = int(
                (self._store.fetchone("SELECT COUNT(*) AS c FROM mcp_tool_pins WHERE workspace_id = ?", (ws,)) or {"c": 0})["c"]
            )
            drifts_cnt = int(
                (self._store.fetchone("SELECT COUNT(*) AS c FROM mcp_pin_drifts WHERE workspace_id = ?", (ws,)) or {"c": 0})["c"]
            )
            pols_cnt = int(
                (self._store.fetchone("SELECT COUNT(*) AS c FROM mcp_pin_policies WHERE workspace_id = ?", (ws,)) or {"c": 0})["c"]
            )
            if not dry_run:
                self._store.execute("DELETE FROM mcp_pin_drifts WHERE workspace_id = ?", (ws,))
                self._store.execute("DELETE FROM mcp_tool_pins WHERE workspace_id = ?", (ws,))
                self._store.execute("DELETE FROM mcp_pin_policies WHERE workspace_id = ?", (ws,))
        return {"pins": pins_cnt, "drifts": drifts_cnt, "policies": pols_cnt}


_PIN_STORE_LOCK = threading.Lock()
_DEFAULT_PIN_STORE: MCPSupplyChainStore | None = None
_DEFAULT_PIN_STATE_DIR: str | None = None


def get_mcp_supply_chain_store() -> MCPSupplyChainStore:
    """Return process singleton MCPSupplyChainStore, rebinding if state dir changes."""
    global _DEFAULT_PIN_STORE, _DEFAULT_PIN_STATE_DIR
    cur_dir = str(get_state_dir())
    with _PIN_STORE_LOCK:
        if _DEFAULT_PIN_STORE is not None and _DEFAULT_PIN_STATE_DIR != cur_dir:
            try:
                _DEFAULT_PIN_STORE.close()
            except Exception:
                _log.debug("failed closing stale MCP supply-chain store", exc_info=True)
            _DEFAULT_PIN_STORE = None
        if _DEFAULT_PIN_STORE is None:
            _DEFAULT_PIN_STORE = MCPSupplyChainStore()
            _DEFAULT_PIN_STATE_DIR = cur_dir
        return _DEFAULT_PIN_STORE


def has_mcp_supply_chain_store() -> bool:
    """Return True if an MCP supply-chain store is loaded or persisted for the current state dir."""
    cur_dir = str(get_state_dir())
    return (
        (_DEFAULT_PIN_STORE is not None and _DEFAULT_PIN_STATE_DIR == cur_dir)
        or configured_relational_dialect() == "postgres"
        or (get_state_dir() / "audit" / "mcp_supply_chain.sqlite").exists()
    )


def resolve_mcp_pin_policy(workspace_id: str = "default") -> MCPPinPolicy:
    """Resolve effective MCP pin policy without creating an uninitialized SQLite store."""
    ws = str(workspace_id or "default").strip() or "default"
    if not has_mcp_supply_chain_store():
        return MCPPinPolicy(workspace_id=ws)
    return get_mcp_supply_chain_store().get_policy(ws)


def reset_mcp_supply_chain_store() -> None:
    global _DEFAULT_PIN_STORE, _DEFAULT_PIN_STATE_DIR
    with _PIN_STORE_LOCK:
        old = _DEFAULT_PIN_STORE
        _DEFAULT_PIN_STORE = None
        _DEFAULT_PIN_STATE_DIR = None
    if old is not None:
        old.close()


__all__ = [
    "MCPPinDrift",
    "MCPPinPolicy",
    "MCPPinVerification",
    "MCPSupplyChainStore",
    "MCPToolPin",
    "PinMode",
    "PinStatus",
    "VALID_PIN_MODES",
    "VALID_PIN_STATUSES",
    "compute_tool_pin_digest",
    "get_mcp_supply_chain_store",
    "has_mcp_supply_chain_store",
    "normalize_tool_manifest",
    "reset_mcp_supply_chain_store",
    "resolve_mcp_pin_policy",
]
