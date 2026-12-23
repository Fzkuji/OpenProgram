"""Durable RelationalStore for sandbox live memory checkpoints, declarative env images & CAS layers."""
from __future__ import annotations

import json
from pathlib import Path
import secrets
import threading
import time
from typing import Any

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

_SQL_V1_SQLITE = """
CREATE TABLE IF NOT EXISTS sandbox_memory_checkpoints (
    checkpoint_id TEXT PRIMARY KEY,
    sandbox_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    driver TEXT NOT NULL,
    fs_snapshot_id TEXT,
    mem_artifact_ref TEXT,
    mem_bytes INTEGER NOT NULL DEFAULT 0,
    state_digest TEXT NOT NULL,
    process_manifest_json TEXT NOT NULL DEFAULT '{}',
    env_state_json TEXT NOT NULL DEFAULT '{}',
    execution_id TEXT,
    step_index INTEGER,
    status TEXT NOT NULL DEFAULT 'ready',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_smc_sandbox_created
    ON sandbox_memory_checkpoints(sandbox_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_smc_ws_created
    ON sandbox_memory_checkpoints(workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS sandbox_env_images (
    image_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    name TEXT NOT NULL,
    spec_hash TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    rootfs_artifact_ref TEXT,
    sbom_json TEXT NOT NULL DEFAULT '{}',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    build_status TEXT NOT NULL DEFAULT 'building',
    build_log_ref TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    last_used_at REAL NOT NULL,
    UNIQUE(workspace_id, spec_hash)
);
CREATE INDEX IF NOT EXISTS idx_sei_ws_created
    ON sandbox_env_images(workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS sandbox_env_layers (
    layer_hash TEXT PRIMARY KEY,
    parent_layer_hash TEXT,
    step_json TEXT NOT NULL,
    artifact_ref TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
"""

_SQL_V1_POSTGRES = """
CREATE TABLE IF NOT EXISTS sandbox_memory_checkpoints (
    checkpoint_id TEXT PRIMARY KEY,
    sandbox_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    driver TEXT NOT NULL,
    fs_snapshot_id TEXT,
    mem_artifact_ref TEXT,
    mem_bytes BIGINT NOT NULL DEFAULT 0,
    state_digest TEXT NOT NULL,
    process_manifest_json TEXT NOT NULL DEFAULT '{}',
    env_state_json TEXT NOT NULL DEFAULT '{}',
    execution_id TEXT,
    step_index INTEGER,
    status TEXT NOT NULL DEFAULT 'ready',
    created_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_smc_sandbox_created
    ON sandbox_memory_checkpoints(sandbox_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_smc_ws_created
    ON sandbox_memory_checkpoints(workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS sandbox_env_images (
    image_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    name TEXT NOT NULL,
    spec_hash TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    rootfs_artifact_ref TEXT,
    sbom_json TEXT NOT NULL DEFAULT '{}',
    size_bytes BIGINT NOT NULL DEFAULT 0,
    build_status TEXT NOT NULL DEFAULT 'building',
    build_log_ref TEXT,
    error TEXT,
    created_at DOUBLE PRECISION NOT NULL,
    last_used_at DOUBLE PRECISION NOT NULL,
    UNIQUE(workspace_id, spec_hash)
);
CREATE INDEX IF NOT EXISTS idx_sei_ws_created
    ON sandbox_env_images(workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS sandbox_env_layers (
    layer_hash TEXT PRIMARY KEY,
    parent_layer_hash TEXT,
    step_json TEXT NOT NULL,
    artifact_ref TEXT NOT NULL,
    size_bytes BIGINT NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL
);
"""

_SQL_V2_SQLITE = """
CREATE TABLE IF NOT EXISTS sandbox_env_layers_scoped (
    workspace_id TEXT NOT NULL,
    layer_hash TEXT NOT NULL,
    parent_layer_hash TEXT,
    step_json TEXT NOT NULL,
    artifact_ref TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    PRIMARY KEY (workspace_id, layer_hash)
);
CREATE INDEX IF NOT EXISTS idx_sels_ws_created
    ON sandbox_env_layers_scoped(workspace_id, created_at DESC);

ALTER TABLE sandbox_env_images ADD COLUMN runtime_env_enc TEXT;
"""

_SQL_V2_POSTGRES = """
CREATE TABLE IF NOT EXISTS sandbox_env_layers_scoped (
    workspace_id TEXT NOT NULL,
    layer_hash TEXT NOT NULL,
    parent_layer_hash TEXT,
    step_json TEXT NOT NULL,
    artifact_ref TEXT NOT NULL,
    size_bytes BIGINT NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (workspace_id, layer_hash)
);
CREATE INDEX IF NOT EXISTS idx_sels_ws_created
    ON sandbox_env_layers_scoped(workspace_id, created_at DESC);

ALTER TABLE sandbox_env_images ADD COLUMN IF NOT EXISTS runtime_env_enc TEXT;
"""

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create sandbox_memory_checkpoints, sandbox_env_images, sandbox_env_layers tables",
        sql_sqlite=_SQL_V1_SQLITE,
        sql_postgres=_SQL_V1_POSTGRES,
    ),
    SchemaMigration(
        version=2,
        description="add workspace-scoped env layers table and sealed runtime env column",
        sql_sqlite=_SQL_V2_SQLITE,
        sql_postgres=_SQL_V2_POSTGRES,
    ),
)

_STORE_LOCK = threading.Lock()
_DEFAULT_IMAGE_STORE: SandboxImageStore | None = None


def _sanitize_spec(spec: dict[str, Any] | None) -> dict[str, Any]:
    """Strip raw env_vars values from persisted/public spec DTOs, retaining only sorted keys."""
    if not isinstance(spec, dict):
        return {}
    out = dict(spec)
    raw_ev = out.pop("env_vars", None)
    if isinstance(raw_ev, dict):
        keys = {str(k) for k in raw_ev.keys()}
        existing = out.get("env_var_keys")
        if isinstance(existing, list):
            keys.update(str(k) for k in existing)
        out["env_var_keys"] = sorted(keys)
    return out


def _sanitize_layer_step(step: dict[str, Any] | None) -> dict[str, Any]:
    """Strip raw env secret values from CAS layer metadata while keeping var_keys."""
    if not isinstance(step, dict):
        return {}
    out = dict(step)
    if out.get("op") == "env" and isinstance(out.get("vars"), dict):
        out["var_keys"] = sorted(str(k) for k in out.pop("vars").keys())
    return out


class SandboxImageStore:
    """Thread-safe repository for memory hibernation checkpoints, images & CAS layers."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        self._custom_state_dir = db_path is not None or store is not None
        resolved = Path(db_path) if db_path is not None else self._default_path()
        self.db_path = resolved
        if store is not None:
            self._store = store
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            self._store = open_relational_store("sandbox_images", resolved)
        self._store.apply_migrations("sandbox_images", _MIGRATIONS)

    @staticmethod
    def _default_path() -> Path:
        return get_state_dir() / "sandboxes" / "sandbox_images.sqlite"

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _row_to_checkpoint(row: Any) -> dict[str, Any]:
        d = dict(row)
        for jkey, outkey in (
            ("process_manifest_json", "process_manifest"),
            ("env_state_json", "env_state"),
        ):
            raw = d.pop(jkey, None)
            try:
                parsed = json.loads(str(raw or "{}"))
            except ValueError:
                parsed = {}
            d[outkey] = parsed if isinstance(parsed, dict) else {}
        return d

    @staticmethod
    def _row_to_image(row: Any) -> dict[str, Any]:
        d = dict(row)
        d.pop("runtime_env_enc", None)
        for jkey, outkey in (("spec_json", "spec"), ("sbom_json", "sbom")):
            raw = d.pop(jkey, None)
            try:
                parsed = json.loads(str(raw or "{}"))
            except ValueError:
                parsed = {}
            cleaned = parsed if isinstance(parsed, dict) else {}
            if outkey == "spec":
                cleaned = _sanitize_spec(cleaned)
            d[outkey] = cleaned
        return d

    @staticmethod
    def _row_to_layer(row: Any) -> dict[str, Any]:
        d = dict(row)
        raw = d.pop("step_json", None)
        try:
            parsed = json.loads(str(raw or "{}"))
        except ValueError:
            parsed = {}
        d["step"] = parsed if isinstance(parsed, dict) else {}
        return d

    # ── Memory Checkpoints ────────────────────────────────────────────────

    def create_checkpoint(
        self,
        *,
        checkpoint_id: str | None = None,
        sandbox_id: str,
        workspace_id: str,
        driver: str,
        fs_snapshot_id: str | None = None,
        mem_artifact_ref: str | None = None,
        mem_bytes: int = 0,
        state_digest: str,
        process_manifest: dict[str, Any] | None = None,
        env_state: dict[str, Any] | None = None,
        execution_id: str | None = None,
        step_index: int | None = None,
        status: str = "ready",
        now: float | None = None,
    ) -> dict[str, Any]:
        cp_id = str(checkpoint_id or f"mcp_{secrets.token_hex(10)}").strip()
        ts = float(now) if now is not None else time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO sandbox_memory_checkpoints (
                    checkpoint_id, sandbox_id, workspace_id, driver, fs_snapshot_id,
                    mem_artifact_ref, mem_bytes, state_digest, process_manifest_json,
                    env_state_json, execution_id, step_index, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cp_id,
                    str(sandbox_id),
                    str(workspace_id or "default"),
                    str(driver),
                    fs_snapshot_id,
                    mem_artifact_ref,
                    max(0, int(mem_bytes)),
                    str(state_digest),
                    json.dumps(process_manifest or {}, ensure_ascii=False, separators=(",", ":")),
                    json.dumps(env_state or {}, ensure_ascii=False, separators=(",", ":")),
                    execution_id,
                    step_index,
                    str(status or "ready"),
                    ts,
                ),
            )
            row = self._store.fetchone(
                "SELECT * FROM sandbox_memory_checkpoints WHERE checkpoint_id = ?",
                (cp_id,),
            )
            assert row is not None
            return self._row_to_checkpoint(row)

    def get_checkpoint(
        self,
        checkpoint_id: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any] | None:
        cp_id = str(checkpoint_id or "").strip()
        if not cp_id:
            return None
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM sandbox_memory_checkpoints WHERE checkpoint_id = ?",
                (cp_id,),
            )
            if row is None:
                return None
            if workspace_id is not None and str(row["workspace_id"]) != workspace_id:
                return None
            return self._row_to_checkpoint(row)

    def list_checkpoints(
        self,
        *,
        sandbox_id: str | None = None,
        workspace_id: str | None = None,
        execution_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if sandbox_id is not None:
            clauses.append("sandbox_id = ?")
            params.append(sandbox_id)
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        if execution_id is not None:
            clauses.append("execution_id = ?")
            params.append(execution_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(500, int(limit)))
        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM sandbox_memory_checkpoints {where} ORDER BY created_at DESC LIMIT ?",
                (*params, lim),
            )
            return [self._row_to_checkpoint(r) for r in rows]

    def update_checkpoint_status(self, checkpoint_id: str, status: str) -> dict[str, Any] | None:
        cp_id = str(checkpoint_id or "").strip()
        with self._lock, self._store.transaction():
            self._store.execute(
                "UPDATE sandbox_memory_checkpoints SET status = ? WHERE checkpoint_id = ?",
                (str(status), cp_id),
            )
            row = self._store.fetchone(
                "SELECT * FROM sandbox_memory_checkpoints WHERE checkpoint_id = ?",
                (cp_id,),
            )
            return self._row_to_checkpoint(row) if row is not None else None

    # ── Declarative Environment Images & CAS Layers ───────────────────────

    def upsert_image(
        self,
        *,
        image_id: str | None = None,
        workspace_id: str,
        name: str,
        spec_hash: str,
        spec: dict[str, Any],
        rootfs_artifact_ref: str | None = None,
        sbom: dict[str, Any] | None = None,
        size_bytes: int = 0,
        build_status: str = "building",
        build_log_ref: str | None = None,
        error: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ws = str(workspace_id or "default").strip() or "default"
        sh = str(spec_hash).strip()
        ts = float(now) if now is not None else time.time()
        sanitized_spec = _sanitize_spec(spec)
        runtime_env_enc: str | None = None
        raw_env = spec.get("env_vars") if isinstance(spec, dict) else None
        if isinstance(raw_env, dict) and raw_env:
            from openprogram.state.secrets.envelope import encrypt_bytes

            clean_env = {str(k): str(v) for k, v in sorted(raw_env.items()) if k is not None and v is not None}
            if clean_env:
                raw_bytes = json.dumps(clean_env, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
                st_dir = self.db_path.parent if self._custom_state_dir else None
                env_doc = encrypt_bytes(
                    raw_bytes,
                    state_dir=st_dir,
                    aad=f"sandbox-image-env:{ws}:{sh}".encode("utf-8"),
                )
                runtime_env_enc = json.dumps(env_doc, separators=(",", ":"))
        with self._lock, self._store.transaction():
            existing = self._store.fetchone(
                "SELECT image_id, created_at FROM sandbox_env_images WHERE workspace_id = ? AND spec_hash = ?",
                (ws, sh),
            )
            iid = str(existing["image_id"]) if existing is not None else str(image_id or f"img_{secrets.token_hex(10)}").strip()
            created_ts = float(existing["created_at"]) if existing is not None else ts
            self._store.execute(
                """
                INSERT INTO sandbox_env_images (
                    image_id, workspace_id, name, spec_hash, spec_json,
                    rootfs_artifact_ref, sbom_json, size_bytes, build_status,
                    build_log_ref, error, created_at, last_used_at, runtime_env_enc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(workspace_id, spec_hash) DO UPDATE SET
                    name = excluded.name,
                    spec_json = excluded.spec_json,
                    rootfs_artifact_ref = COALESCE(excluded.rootfs_artifact_ref, sandbox_env_images.rootfs_artifact_ref),
                    sbom_json = excluded.sbom_json,
                    size_bytes = excluded.size_bytes,
                    build_status = excluded.build_status,
                    build_log_ref = COALESCE(excluded.build_log_ref, sandbox_env_images.build_log_ref),
                    error = excluded.error,
                    last_used_at = excluded.last_used_at,
                    runtime_env_enc = COALESCE(excluded.runtime_env_enc, sandbox_env_images.runtime_env_enc)
                """,
                (
                    iid,
                    ws,
                    str(name).strip()[:128] or "env-image",
                    sh,
                    json.dumps(sanitized_spec, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                    rootfs_artifact_ref,
                    json.dumps(sbom or {}, ensure_ascii=False, separators=(",", ":")),
                    max(0, int(size_bytes)),
                    str(build_status or "building"),
                    build_log_ref,
                    error,
                    created_ts,
                    ts,
                    runtime_env_enc,
                ),
            )
            row = self._store.fetchone(
                "SELECT * FROM sandbox_env_images WHERE workspace_id = ? AND spec_hash = ?",
                (ws, sh),
            )
            assert row is not None
            return self._row_to_image(row)

    def get_image_runtime_env(self, image_id: str, *, workspace_id: str | None = None) -> dict[str, str]:
        """Decrypt sealed runtime env_vars for internal sandbox provisioning only (never exposed in DTOs)."""
        iid = str(image_id or "").strip()
        if not iid:
            return {}
        with self._lock:
            row = self._store.fetchone(
                "SELECT workspace_id, spec_hash, runtime_env_enc FROM sandbox_env_images WHERE image_id = ?",
                (iid,),
            )
        if row is None:
            return {}
        row_ws = str(row["workspace_id"])
        if workspace_id is not None and row_ws != workspace_id:
            return {}
        enc_raw = row["runtime_env_enc"]
        if not enc_raw:
            return {}
        from openprogram.state.secrets.envelope import decrypt_bytes

        st_dir = self.db_path.parent if self._custom_state_dir else None
        plain = decrypt_bytes(
            str(enc_raw),
            state_dir=st_dir,
            aad=f"sandbox-image-env:{row_ws}:{row['spec_hash']}".encode("utf-8"),
        )
        parsed = json.loads(plain.decode("utf-8"))
        if not isinstance(parsed, dict):
            return {}
        return {str(k): str(v) for k, v in parsed.items() if k is not None and v is not None}

    def get_image(self, image_id: str, *, workspace_id: str | None = None) -> dict[str, Any] | None:
        iid = str(image_id or "").strip()
        if not iid:
            return None
        with self._lock:
            row = self._store.fetchone("SELECT * FROM sandbox_env_images WHERE image_id = ?", (iid,))
            if row is None:
                return None
            if workspace_id is not None and str(row["workspace_id"]) != workspace_id:
                return None
            return self._row_to_image(row)

    def get_image_by_spec_hash(self, workspace_id: str, spec_hash: str) -> dict[str, Any] | None:
        ws = str(workspace_id or "default").strip() or "default"
        sh = str(spec_hash or "").strip()
        if not sh:
            return None
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM sandbox_env_images WHERE workspace_id = ? AND spec_hash = ?",
                (ws, sh),
            )
            return self._row_to_image(row) if row is not None else None

    def list_images(self, *, workspace_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        lim = max(1, min(500, int(limit)))
        with self._lock:
            if workspace_id is not None:
                rows = self._store.fetchall(
                    "SELECT * FROM sandbox_env_images WHERE workspace_id = ? ORDER BY created_at DESC LIMIT ?",
                    (workspace_id, lim),
                )
            else:
                rows = self._store.fetchall(
                    "SELECT * FROM sandbox_env_images ORDER BY created_at DESC LIMIT ?",
                    (lim,),
                )
            return [self._row_to_image(r) for r in rows]

    def touch_image(self, image_id: str, *, now: float | None = None) -> None:
        ts = float(now) if now is not None else time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                "UPDATE sandbox_env_images SET last_used_at = ? WHERE image_id = ?",
                (ts, str(image_id or "")),
            )

    def delete_image(self, image_id: str, *, workspace_id: str | None = None) -> bool:
        iid = str(image_id or "").strip()
        if not iid:
            return False
        with self._lock, self._store.transaction():
            row = self._store.fetchone("SELECT workspace_id FROM sandbox_env_images WHERE image_id = ?", (iid,))
            if row is None:
                return False
            if workspace_id is not None and str(row["workspace_id"]) != workspace_id:
                return False
            cur = self._store.execute("DELETE FROM sandbox_env_images WHERE image_id = ?", (iid,))
            return int(getattr(cur, "rowcount", 0) or 0) > 0

    def put_layer(
        self,
        layer_hash: str,
        *,
        workspace_id: str = "default",
        parent_layer_hash: str | None,
        step: dict[str, Any],
        artifact_ref: str,
        size_bytes: int,
        now: float | None = None,
    ) -> dict[str, Any]:
        ws = str(workspace_id or "default").strip() or "default"
        lh = str(layer_hash).strip()
        ts = float(now) if now is not None else time.time()
        clean_step = _sanitize_layer_step(step)
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO sandbox_env_layers_scoped (
                    workspace_id, layer_hash, parent_layer_hash, step_json, artifact_ref, size_bytes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(workspace_id, layer_hash) DO UPDATE SET
                    artifact_ref = excluded.artifact_ref,
                    size_bytes = excluded.size_bytes
                """,
                (
                    ws,
                    lh,
                    parent_layer_hash,
                    json.dumps(clean_step, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                    str(artifact_ref),
                    max(0, int(size_bytes)),
                    ts,
                ),
            )
            row = self._store.fetchone(
                "SELECT * FROM sandbox_env_layers_scoped WHERE workspace_id = ? AND layer_hash = ?",
                (ws, lh),
            )
            assert row is not None
            return self._row_to_layer(row)

    def get_layer(self, layer_hash: str, *, workspace_id: str = "default") -> dict[str, Any] | None:
        ws = str(workspace_id or "default").strip() or "default"
        lh = str(layer_hash or "").strip()
        if not lh:
            return None
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM sandbox_env_layers_scoped WHERE workspace_id = ? AND layer_hash = ?",
                (ws, lh),
            )
            return self._row_to_layer(row) if row is not None else None

    def list_layers(self, *, workspace_id: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        lim = max(1, min(2000, int(limit)))
        with self._lock:
            if workspace_id is not None:
                ws = str(workspace_id or "default").strip() or "default"
                rows = self._store.fetchall(
                    "SELECT * FROM sandbox_env_layers_scoped WHERE workspace_id = ? ORDER BY created_at DESC LIMIT ?",
                    (ws, lim),
                )
            else:
                rows = self._store.fetchall(
                    "SELECT * FROM sandbox_env_layers_scoped ORDER BY created_at DESC LIMIT ?",
                    (lim,),
                )
            return [self._row_to_layer(r) for r in rows]


def get_sandbox_image_store() -> SandboxImageStore:
    global _DEFAULT_IMAGE_STORE
    with _STORE_LOCK:
        if _DEFAULT_IMAGE_STORE is None:
            _DEFAULT_IMAGE_STORE = SandboxImageStore()
        return _DEFAULT_IMAGE_STORE


def reset_sandbox_image_store() -> None:
    global _DEFAULT_IMAGE_STORE
    with _STORE_LOCK:
        inst = _DEFAULT_IMAGE_STORE
        _DEFAULT_IMAGE_STORE = None
    if inst is not None:
        inst.close()


__all__ = [
    "SandboxImageStore",
    "get_sandbox_image_store",
    "reset_sandbox_image_store",
]
