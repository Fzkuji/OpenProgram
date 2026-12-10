"""RelationalStore persistence for learned bandit & cost-quality cascade routing."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import logging
import math
from pathlib import Path
import re
import threading
import time
from typing import Any, Mapping, Sequence
import uuid

from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

_log = logging.getLogger(__name__)

_BANDIT_SQL_SQLITE_V1 = """
CREATE TABLE IF NOT EXISTS routing_cascade_policies (
    workspace_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 0,
    algorithm TEXT NOT NULL DEFAULT 'linucb',
    alpha REAL NOT NULL DEFAULT 1.0,
    cost_weight REAL NOT NULL DEFAULT 0.35,
    latency_weight REAL NOT NULL DEFAULT 0.15,
    escalation_confidence_threshold REAL NOT NULL DEFAULT 0.65,
    max_cascades INTEGER NOT NULL DEFAULT 2,
    prefer_mesh_gpu INTEGER NOT NULL DEFAULT 1,
    tiers_json TEXT NOT NULL,
    frontier_baseline_model TEXT NOT NULL DEFAULT '',
    frontier_baseline_cost_per_1k REAL NOT NULL DEFAULT 0.015,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS routing_bandit_arms (
    workspace_id TEXT NOT NULL,
    arm_id TEXT NOT NULL,
    model TEXT NOT NULL,
    tier TEXT NOT NULL,
    dim INTEGER NOT NULL DEFAULT 8,
    a_matrix_json TEXT NOT NULL,
    b_vec_json TEXT NOT NULL,
    beta_alpha REAL NOT NULL DEFAULT 2.0,
    beta_beta REAL NOT NULL DEFAULT 1.0,
    pulls INTEGER NOT NULL DEFAULT 0,
    successes INTEGER NOT NULL DEFAULT 0,
    escalations INTEGER NOT NULL DEFAULT 0,
    total_reward REAL NOT NULL DEFAULT 0.0,
    total_cost_usd REAL NOT NULL DEFAULT 0.0,
    total_latency_ms REAL NOT NULL DEFAULT 0.0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (workspace_id, arm_id)
);
CREATE INDEX IF NOT EXISTS idx_rba_ws ON routing_bandit_arms(workspace_id);

CREATE TABLE IF NOT EXISTS routing_cascade_decisions (
    decision_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    requested_model TEXT NOT NULL,
    selected_arm_id TEXT NOT NULL,
    selected_model TEXT NOT NULL,
    final_model TEXT NOT NULL,
    escalated INTEGER NOT NULL DEFAULT 0,
    escalation_reason TEXT NOT NULL DEFAULT '',
    complexity_score REAL NOT NULL,
    complexity_bucket TEXT NOT NULL,
    features_json TEXT NOT NULL,
    draft_confidence REAL,
    actual_cost_usd REAL NOT NULL DEFAULT 0.0,
    baseline_cost_usd REAL NOT NULL DEFAULT 0.0,
    cost_saved_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms REAL NOT NULL DEFAULT 0.0,
    quality_score REAL,
    reward REAL,
    feedback_note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rcd_ws_created
    ON routing_cascade_decisions(workspace_id, created_at);
"""

_BANDIT_SQL_POSTGRES_V1 = _BANDIT_SQL_SQLITE_V1.replace(
    " REAL NOT NULL", " DOUBLE PRECISION NOT NULL"
).replace(" REAL,", " DOUBLE PRECISION,")

_BANDIT_SQL_SQLITE_V2 = """
ALTER TABLE routing_cascade_decisions ADD COLUMN feedback_submitted_at REAL;
"""

_BANDIT_SQL_POSTGRES_V2 = """
ALTER TABLE routing_cascade_decisions ADD COLUMN IF NOT EXISTS feedback_submitted_at DOUBLE PRECISION;
"""

_BANDIT_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create routing_cascade_policies, routing_bandit_arms, and routing_cascade_decisions",
        sql_sqlite=_BANDIT_SQL_SQLITE_V1,
        sql_postgres=_BANDIT_SQL_POSTGRES_V1,
    ),
    SchemaMigration(
        version=2,
        description="add one-shot feedback_submitted_at column on routing_cascade_decisions",
        sql_sqlite=_BANDIT_SQL_SQLITE_V2,
        sql_postgres=_BANDIT_SQL_POSTGRES_V2,
    ),
)

_KV_NS = "bandit_routing_policy"
_KV_VER_KEY = "version"

VALID_ALGORITHMS = frozenset({"linucb", "thompson"})
VALID_TIERS = frozenset({"free_mesh", "fast", "balanced", "frontier"})
TIER_RANK = {"free_mesh": 0, "fast": 1, "balanced": 2, "frontier": 3}

_FEATURE_DIM = 8
_MAX_TIERS = 32
_MAX_DECISIONS_PER_WORKSPACE = 10_000
_SAFE_WS_RE = re.compile(r"^(?:\*|[A-Za-z0-9][A-Za-z0-9_.:-]{0,127})$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,191}$")


def _validate_workspace_id(workspace_id: str, *, allow_wildcard: bool = False) -> str:
    ws = str(workspace_id or "").strip() or "default"
    if ws == "*" and not allow_wildcard:
        raise ValueError("wildcard workspace_id '*' is not allowed here")
    if not _SAFE_WS_RE.fullmatch(ws):
        raise ValueError(f"invalid workspace_id: {workspace_id!r}")
    return ws


def _validate_safe_id(val: Any, name: str) -> str:
    if not isinstance(val, str):
        raise ValueError(f"{name} must be a non-empty string")
    s = val.strip()
    if not s or not _SAFE_ID_RE.fullmatch(s):
        raise ValueError(f"invalid {name}: {val!r}")
    return s


def _validate_float(val: Any, name: str, *, minimum: float, maximum: float) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    num = float(val)
    if not math.isfinite(num) or num < minimum or num > maximum:
        raise ValueError(f"{name} must be within [{minimum}, {maximum}]")
    return num


def _validate_int(val: Any, name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{name} must be an integer")
    if val < minimum or val > maximum:
        raise ValueError(f"{name} must be within [{minimum}, {maximum}]")
    return int(val)


def _identity_matrix(dim: int = _FEATURE_DIM) -> list[list[float]]:
    return [[1.0 if i == j else 0.0 for j in range(dim)] for i in range(dim)]


def _zero_vector(dim: int = _FEATURE_DIM) -> list[float]:
    return [0.0 for _ in range(dim)]


def normalize_features(features: Sequence[float] | None, dim: int = _FEATURE_DIM) -> list[float]:
    if not features:
        vec = [0.0] * dim
        vec[-1] = 1.0
        return vec
    out: list[float] = []
    for x in list(features)[:dim]:
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(float(x)):
            out.append(0.0)
        else:
            out.append(max(-10.0, min(10.0, float(x))))
    while len(out) < dim:
        out.append(1.0 if len(out) == dim - 1 else 0.0)
    return out


@dataclass(frozen=True)
class CascadeTierArm:
    """Configured model arm participating in complexity-aware cascade routing."""

    arm_id: str
    model: str
    tier: str = "fast"
    unit_cost_per_1k: float = 0.001
    quality_prior: float = 0.70
    max_complexity: float = 0.70
    enabled: bool = True
    provider: str = ""
    is_mesh_gpu: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def validate_tier_arms(raw: Any) -> list[CascadeTierArm]:
    if raw is None:
        return []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise ValueError("tiers must be a list of tier arm objects")
    if len(raw) > _MAX_TIERS:
        raise ValueError(f"tiers exceeds maximum ({_MAX_TIERS})")
    arms: list[CascadeTierArm] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw):
        if isinstance(item, CascadeTierArm):
            item_map: Mapping[str, Any] = item.to_dict()
        elif isinstance(item, Mapping):
            item_map = item
        else:
            raise ValueError(f"tiers[{idx}] must be an object")
        model = _validate_safe_id(item_map.get("model"), f"tiers[{idx}].model")
        tier_raw = str(item_map.get("tier") or "fast").strip().lower()
        if tier_raw not in VALID_TIERS:
            raise ValueError(f"tiers[{idx}].tier must be one of {sorted(VALID_TIERS)}")
        arm_id_raw = item_map.get("arm_id")
        arm_id = (
            _validate_safe_id(arm_id_raw, f"tiers[{idx}].arm_id")
            if arm_id_raw is not None
            else f"{tier_raw}:{model}"
        )
        if arm_id in seen_ids:
            raise ValueError(f"duplicate arm_id {arm_id!r} in tiers")
        seen_ids.add(arm_id)
        default_cost = {
            "free_mesh": 0.0,
            "fast": 0.0008,
            "balanced": 0.004,
            "frontier": 0.015,
        }[tier_raw]
        default_quality = {
            "free_mesh": 0.62,
            "fast": 0.68,
            "balanced": 0.82,
            "frontier": 0.94,
        }[tier_raw]
        default_max_c = {
            "free_mesh": 0.45,
            "fast": 0.55,
            "balanced": 0.80,
            "frontier": 1.0,
        }[tier_raw]
        unit_cost = _validate_float(
            item_map.get("unit_cost_per_1k", default_cost),
            f"tiers[{idx}].unit_cost_per_1k",
            minimum=0.0,
            maximum=100.0,
        )
        quality_prior = _validate_float(
            item_map.get("quality_prior", default_quality),
            f"tiers[{idx}].quality_prior",
            minimum=0.0,
            maximum=1.0,
        )
        max_complexity = _validate_float(
            item_map.get("max_complexity", default_max_c),
            f"tiers[{idx}].max_complexity",
            minimum=0.0,
            maximum=1.0,
        )
        enabled_raw = item_map.get("enabled", True)
        if not isinstance(enabled_raw, bool):
            raise ValueError(f"tiers[{idx}].enabled must be a boolean")
        provider = str(item_map.get("provider") or "").strip()[:64]
        is_mesh_raw = item_map.get("is_mesh_gpu", tier_raw == "free_mesh")
        if not isinstance(is_mesh_raw, bool):
            raise ValueError(f"tiers[{idx}].is_mesh_gpu must be a boolean")
        arms.append(
            CascadeTierArm(
                arm_id=arm_id,
                model=model,
                tier=tier_raw,
                unit_cost_per_1k=unit_cost,
                quality_prior=quality_prior,
                max_complexity=max_complexity,
                enabled=enabled_raw,
                provider=provider,
                is_mesh_gpu=is_mesh_raw,
            )
        )
    return arms


@dataclass(frozen=True)
class CascadeRoutingPolicy:
    """Persisted per-workspace adaptive complexity/bandit cascade policy."""

    workspace_id: str
    enabled: bool
    algorithm: str
    alpha: float
    cost_weight: float
    latency_weight: float
    escalation_confidence_threshold: float
    max_cascades: int
    prefer_mesh_gpu: bool
    tiers: list[CascadeTierArm]
    frontier_baseline_model: str
    frontier_baseline_cost_per_1k: float
    version: int
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "enabled": self.enabled,
            "algorithm": self.algorithm,
            "alpha": self.alpha,
            "cost_weight": self.cost_weight,
            "latency_weight": self.latency_weight,
            "escalation_confidence_threshold": self.escalation_confidence_threshold,
            "max_cascades": self.max_cascades,
            "prefer_mesh_gpu": self.prefer_mesh_gpu,
            "tiers": [t.to_dict() for t in self.tiers],
            "frontier_baseline_model": self.frontier_baseline_model,
            "frontier_baseline_cost_per_1k": self.frontier_baseline_cost_per_1k,
            "version": self.version,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class BanditArmState:
    """Persisted LinUCB (A, b) and Thompson Beta(alpha, beta) posterior for one arm."""

    workspace_id: str
    arm_id: str
    model: str
    tier: str
    dim: int
    a_matrix: list[list[float]]
    b_vec: list[float]
    beta_alpha: float
    beta_beta: float
    pulls: int
    successes: int
    escalations: int
    total_reward: float
    total_cost_usd: float
    total_latency_ms: float
    updated_at: float

    def summary(self) -> dict[str, Any]:
        avg_reward = self.total_reward / self.pulls if self.pulls > 0 else 0.0
        avg_latency = self.total_latency_ms / self.pulls if self.pulls > 0 else 0.0
        esc_rate = self.escalations / self.pulls if self.pulls > 0 else 0.0
        return {
            "workspace_id": self.workspace_id,
            "arm_id": self.arm_id,
            "model": self.model,
            "tier": self.tier,
            "pulls": self.pulls,
            "successes": self.successes,
            "escalations": self.escalations,
            "escalation_rate": round(esc_rate, 4),
            "avg_reward": round(avg_reward, 4),
            "total_cost_usd": round(self.total_cost_usd, 6),
            "avg_latency_ms": round(avg_latency, 2),
            "beta_alpha": round(self.beta_alpha, 4),
            "beta_beta": round(self.beta_beta, 4),
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class CascadeDecisionRecord:
    """Audited routing decision and realized cost/quality/escalation outcome."""

    decision_id: str
    workspace_id: str
    endpoint: str
    requested_model: str
    selected_arm_id: str
    selected_model: str
    final_model: str
    escalated: bool
    escalation_reason: str
    complexity_score: float
    complexity_bucket: str
    features: list[float] = field(default_factory=list)
    draft_confidence: float | None = None
    actual_cost_usd: float = 0.0
    baseline_cost_usd: float = 0.0
    cost_saved_usd: float = 0.0
    latency_ms: float = 0.0
    quality_score: float | None = None
    reward: float | None = None
    feedback_note: str = ""
    created_at: float = 0.0
    feedback_submitted_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class BanditRoutingStore:
    """SQLite/PostgreSQL RelationalStore backing cascade policies, posteriors, and savings."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._policies: dict[str, CascadeRoutingPolicy] = {}
        self._loaded = False
        self._local_version = ""
        self._version_checked_at = 0.0
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        if store is not None:
            self._store = store
            self.db_path = db_path or self._default_path()
            self._store.apply_migrations("bandit_routing", _BANDIT_MIGRATIONS)
            self._reload_policies_locked()
            return
        resolved = db_path or self._default_path()
        self.db_path = resolved
        resolved.parent.mkdir(parents=True, exist_ok=True)
        self._store = open_relational_store("bandit_routing", resolved)
        self._store.apply_migrations("bandit_routing", _BANDIT_MIGRATIONS)
        self._reload_policies_locked()

    @staticmethod
    def _default_path() -> Path:
        return get_state_dir() / "audit" / "bandit_routing.sqlite"

    def close(self) -> None:
        with self._lock:
            self._store.close()
            self._policies.clear()
            self._loaded = False

    def _read_remote_version(self) -> str | None:
        try:
            from openprogram.state.backend_adapter import get_state_backend_adapter

            raw = get_state_backend_adapter().get(_KV_NS, _KV_VER_KEY)
            if isinstance(raw, (bytes, bytearray)) and raw:
                return raw.decode("utf-8", errors="ignore")
        except Exception:
            _log.debug("bandit routing KV read skipped", exc_info=True)
        return None

    def _bump_remote_version(self) -> None:
        ver = f"{time.time():.6f}:{len(self._policies)}"
        self._local_version = ver
        self._version_checked_at = time.monotonic()
        try:
            from openprogram.state.backend_adapter import get_state_backend_adapter

            get_state_backend_adapter().set(_KV_NS, _KV_VER_KEY, ver.encode("utf-8"))
        except Exception:
            _log.debug("bandit routing KV write skipped", exc_info=True)

    def _row_to_policy(self, row: Any) -> CascadeRoutingPolicy:
        raw_tiers: Any = []
        try:
            raw_tiers = json.loads(str(row["tiers_json"] or "[]"))
        except ValueError:
            raw_tiers = []
        try:
            tiers = validate_tier_arms(raw_tiers if isinstance(raw_tiers, list) else [])
        except ValueError:
            tiers = []
        return CascadeRoutingPolicy(
            workspace_id=str(row["workspace_id"]),
            enabled=bool(int(row["enabled"] or 0)),
            algorithm=str(row["algorithm"] or "linucb"),
            alpha=float(row["alpha"] if row["alpha"] is not None else 1.0),
            cost_weight=float(row["cost_weight"] if row["cost_weight"] is not None else 0.35),
            latency_weight=float(row["latency_weight"] if row["latency_weight"] is not None else 0.15),
            escalation_confidence_threshold=float(
                row["escalation_confidence_threshold"]
                if row["escalation_confidence_threshold"] is not None
                else 0.65
            ),
            max_cascades=int(row["max_cascades"] or 2),
            prefer_mesh_gpu=bool(int(row["prefer_mesh_gpu"] if row["prefer_mesh_gpu"] is not None else 1)),
            tiers=tiers,
            frontier_baseline_model=str(row["frontier_baseline_model"] or ""),
            frontier_baseline_cost_per_1k=float(
                row["frontier_baseline_cost_per_1k"]
                if row["frontier_baseline_cost_per_1k"] is not None
                else 0.015
            ),
            version=int(row["version"] or 1),
            updated_at=float(row["updated_at"] or 0.0),
        )

    def _db_version_sentinel_locked(self) -> str:
        row = self._store.fetchone(
            "SELECT COALESCE(MAX(updated_at), 0.0) AS mx, COUNT(*) AS cnt FROM routing_cascade_policies"
        )
        if row is None:
            return "db:0.000000:0"
        return f"db:{float(row['mx'] or 0.0):.6f}:{int(row['cnt'] or 0)}"

    def _reload_policies_locked(self) -> None:
        remote = self._read_remote_version()
        rows = self._store.fetchall("SELECT * FROM routing_cascade_policies ORDER BY workspace_id ASC")
        self._policies = {str(r["workspace_id"]): self._row_to_policy(r) for r in rows}
        self._loaded = True
        self._local_version = remote if remote else self._db_version_sentinel_locked()
        self._version_checked_at = time.monotonic()

    def _ensure_fresh_locked(self) -> None:
        now_m = time.monotonic()
        if not self._loaded:
            self._reload_policies_locked()
            return
        if (now_m - self._version_checked_at) >= 1.0:
            self._version_checked_at = now_m
            remote = self._read_remote_version()
            if remote is not None:
                if remote != self._local_version:
                    self._reload_policies_locked()
            else:
                db_ver = self._db_version_sentinel_locked()
                if db_ver != self._local_version:
                    self._reload_policies_locked()

    def get_policy(self, workspace_id: str, *, fallback_global: bool = True) -> CascadeRoutingPolicy | None:
        ws = _validate_workspace_id(workspace_id, allow_wildcard=True)
        with self._lock:
            self._ensure_fresh_locked()
            found = self._policies.get(ws)
            if found is None and fallback_global and ws != "*":
                found = self._policies.get("*")
            return found

    def upsert_policy(
        self,
        workspace_id: str,
        *,
        enabled: bool = True,
        algorithm: str = "linucb",
        alpha: float = 1.0,
        cost_weight: float = 0.35,
        latency_weight: float = 0.15,
        escalation_confidence_threshold: float = 0.65,
        max_cascades: int = 2,
        prefer_mesh_gpu: bool = True,
        tiers: Sequence[CascadeTierArm | Mapping[str, Any]] | None = None,
        frontier_baseline_model: str = "",
        frontier_baseline_cost_per_1k: float = 0.015,
    ) -> CascadeRoutingPolicy:
        ws = _validate_workspace_id(workspace_id, allow_wildcard=True)
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        if not isinstance(prefer_mesh_gpu, bool):
            raise ValueError("prefer_mesh_gpu must be a boolean")
        algo = str(algorithm or "linucb").strip().lower()
        if algo not in VALID_ALGORITHMS:
            raise ValueError(f"algorithm must be one of {sorted(VALID_ALGORITHMS)}")
        clean_alpha = _validate_float(alpha, "alpha", minimum=0.0, maximum=10.0)
        clean_cw = _validate_float(cost_weight, "cost_weight", minimum=0.0, maximum=10.0)
        clean_lw = _validate_float(latency_weight, "latency_weight", minimum=0.0, maximum=10.0)
        clean_thresh = _validate_float(
            escalation_confidence_threshold,
            "escalation_confidence_threshold",
            minimum=0.0,
            maximum=1.0,
        )
        clean_max_c = _validate_int(max_cascades, "max_cascades", minimum=1, maximum=3)
        clean_tiers = validate_tier_arms(tiers)
        base_model = ""
        if str(frontier_baseline_model or "").strip():
            base_model = _validate_safe_id(str(frontier_baseline_model).strip(), "frontier_baseline_model")
        base_cost = _validate_float(
            frontier_baseline_cost_per_1k,
            "frontier_baseline_cost_per_1k",
            minimum=0.0,
            maximum=100.0,
        )
        tiers_json = json.dumps([t.to_dict() for t in clean_tiers], separators=(",", ":"), sort_keys=True)
        now = time.time()

        with self._lock:
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO routing_cascade_policies (
                        workspace_id, enabled, algorithm, alpha, cost_weight, latency_weight,
                        escalation_confidence_threshold, max_cascades, prefer_mesh_gpu,
                        tiers_json, frontier_baseline_model, frontier_baseline_cost_per_1k,
                        version, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(workspace_id) DO UPDATE SET
                        enabled = excluded.enabled,
                        algorithm = excluded.algorithm,
                        alpha = excluded.alpha,
                        cost_weight = excluded.cost_weight,
                        latency_weight = excluded.latency_weight,
                        escalation_confidence_threshold = excluded.escalation_confidence_threshold,
                        max_cascades = excluded.max_cascades,
                        prefer_mesh_gpu = excluded.prefer_mesh_gpu,
                        tiers_json = excluded.tiers_json,
                        frontier_baseline_model = excluded.frontier_baseline_model,
                        frontier_baseline_cost_per_1k = excluded.frontier_baseline_cost_per_1k,
                        version = routing_cascade_policies.version + 1,
                        updated_at = excluded.updated_at
                    """,
                    (
                        ws,
                        1 if enabled else 0,
                        algo,
                        clean_alpha,
                        clean_cw,
                        clean_lw,
                        clean_thresh,
                        clean_max_c,
                        1 if prefer_mesh_gpu else 0,
                        tiers_json,
                        base_model,
                        base_cost,
                        now,
                    ),
                )
            self._reload_policies_locked()
            self._bump_remote_version()
            pol = self._policies[ws]
            return pol

    def delete_policy(self, workspace_id: str) -> bool:
        ws = _validate_workspace_id(workspace_id, allow_wildcard=True)
        with self._lock:
            with self._store.transaction():
                cur = self._store.execute(
                    "DELETE FROM routing_cascade_policies WHERE workspace_id = ?",
                    (ws,),
                )
                deleted = int(cur.rowcount or 0) > 0
            if deleted:
                self._policies.pop(ws, None)
                self._bump_remote_version()
            return deleted

    def _row_to_arm(self, row: Any) -> BanditArmState:
        dim = int(row["dim"] or _FEATURE_DIM)
        try:
            a_mat = json.loads(str(row["a_matrix_json"] or "[]"))
        except ValueError:
            a_mat = _identity_matrix(dim)
        if not isinstance(a_mat, list) or len(a_mat) != dim:
            a_mat = _identity_matrix(dim)
        try:
            b_vec = json.loads(str(row["b_vec_json"] or "[]"))
        except ValueError:
            b_vec = _zero_vector(dim)
        if not isinstance(b_vec, list) or len(b_vec) != dim:
            b_vec = _zero_vector(dim)
        return BanditArmState(
            workspace_id=str(row["workspace_id"]),
            arm_id=str(row["arm_id"]),
            model=str(row["model"]),
            tier=str(row["tier"]),
            dim=dim,
            a_matrix=[[float(c) for c in r[:dim]] for r in a_mat],
            b_vec=[float(v) for v in b_vec[:dim]],
            beta_alpha=float(row["beta_alpha"] if row["beta_alpha"] is not None else 2.0),
            beta_beta=float(row["beta_beta"] if row["beta_beta"] is not None else 1.0),
            pulls=int(row["pulls"] or 0),
            successes=int(row["successes"] or 0),
            escalations=int(row["escalations"] or 0),
            total_reward=float(row["total_reward"] or 0.0),
            total_cost_usd=float(row["total_cost_usd"] or 0.0),
            total_latency_ms=float(row["total_latency_ms"] or 0.0),
            updated_at=float(row["updated_at"] or 0.0),
        )

    def get_or_init_arm(
        self,
        workspace_id: str,
        arm_id: str,
        *,
        model: str,
        tier: str,
        dim: int = _FEATURE_DIM,
    ) -> BanditArmState:
        ws = _validate_workspace_id(workspace_id)
        aid = _validate_safe_id(arm_id, "arm_id")
        clean_model = _validate_safe_id(model, "model")
        clean_tier = str(tier or "fast").strip().lower()
        if clean_tier not in VALID_TIERS:
            raise ValueError(f"invalid tier: {tier!r}")
        now = time.time()
        a_json = json.dumps(_identity_matrix(dim), separators=(",", ":"))
        b_json = json.dumps(_zero_vector(dim), separators=(",", ":"))
        with self._lock:
            with self._store.transaction():
                row = self._store.fetchone(
                    "SELECT * FROM routing_bandit_arms WHERE workspace_id = ? AND arm_id = ?",
                    (ws, aid),
                )
                if row is not None:
                    return self._row_to_arm(row)
                self._store.execute(
                    """
                    INSERT INTO routing_bandit_arms (
                        workspace_id, arm_id, model, tier, dim,
                        a_matrix_json, b_vec_json, beta_alpha, beta_beta,
                        pulls, successes, escalations,
                        total_reward, total_cost_usd, total_latency_ms, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, 2.0, 1.0, 0, 0, 0, 0.0, 0.0, 0.0, ?)
                    ON CONFLICT(workspace_id, arm_id) DO NOTHING
                    """,
                    (ws, aid, clean_model, clean_tier, dim, a_json, b_json, now),
                )
                created = self._store.fetchone(
                    "SELECT * FROM routing_bandit_arms WHERE workspace_id = ? AND arm_id = ?",
                    (ws, aid),
                )
                assert created is not None
                return self._row_to_arm(created)

    def get_arm(self, workspace_id: str, arm_id: str) -> BanditArmState | None:
        ws = _validate_workspace_id(workspace_id)
        aid = _validate_safe_id(arm_id, "arm_id")
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM routing_bandit_arms WHERE workspace_id = ? AND arm_id = ?",
                (ws, aid),
            )
            return self._row_to_arm(row) if row is not None else None

    def list_arms(self, workspace_id: str) -> list[BanditArmState]:
        ws = _validate_workspace_id(workspace_id)
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM routing_bandit_arms WHERE workspace_id = ? ORDER BY pulls DESC, arm_id ASC",
                (ws,),
            )
            return [self._row_to_arm(r) for r in rows]

    def update_arm_posterior(
        self,
        workspace_id: str,
        arm_id: str,
        *,
        model: str,
        tier: str,
        features: Sequence[float],
        reward: float,
        success: bool,
        escalated: bool = False,
        cost_usd: float = 0.0,
        latency_ms: float = 0.0,
    ) -> BanditArmState:
        ws = _validate_workspace_id(workspace_id)
        aid = _validate_safe_id(arm_id, "arm_id")
        clean_model = _validate_safe_id(model, "model")
        clean_tier = str(tier or "fast").strip().lower()
        if clean_tier not in VALID_TIERS:
            clean_tier = "fast"
        r_val = _validate_float(reward, "reward", minimum=0.0, maximum=1.0)
        c_val = _validate_float(cost_usd, "cost_usd", minimum=0.0, maximum=1_000_000.0)
        l_val = _validate_float(latency_ms, "latency_ms", minimum=0.0, maximum=3_600_000.0)
        x = normalize_features(features, _FEATURE_DIM)
        now = time.time()

        with self._lock:
            with self._store.transaction():
                if self.dialect == "postgres":
                    self._store.execute(
                        """
                        INSERT INTO routing_bandit_arms (
                            workspace_id, arm_id, model, tier, dim,
                            a_matrix_json, b_vec_json, beta_alpha, beta_beta,
                            pulls, successes, escalations,
                            total_reward, total_cost_usd, total_latency_ms, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, 2.0, 1.0, 0, 0, 0, 0.0, 0.0, 0.0, ?)
                        ON CONFLICT(workspace_id, arm_id) DO NOTHING
                        """,
                        (
                            ws,
                            aid,
                            clean_model,
                            clean_tier,
                            _FEATURE_DIM,
                            json.dumps(_identity_matrix(_FEATURE_DIM), separators=(",", ":")),
                            json.dumps(_zero_vector(_FEATURE_DIM), separators=(",", ":")),
                            now,
                        ),
                    )
                    row = self._store.fetchone(
                        "SELECT * FROM routing_bandit_arms WHERE workspace_id = ? AND arm_id = ? FOR UPDATE",
                        (ws, aid),
                    )
                else:
                    row = self._store.fetchone(
                        "SELECT * FROM routing_bandit_arms WHERE workspace_id = ? AND arm_id = ?",
                        (ws, aid),
                    )
                if row is None:
                    a_mat = _identity_matrix(_FEATURE_DIM)
                    b_vec = _zero_vector(_FEATURE_DIM)
                    beta_a, beta_b = 2.0, 1.0
                    pulls, successes, escalations = 0, 0, 0
                    total_reward, total_cost, total_lat = 0.0, 0.0, 0.0
                else:
                    arm = self._row_to_arm(row)
                    a_mat = [list(r) for r in arm.a_matrix]
                    b_vec = list(arm.b_vec)
                    beta_a, beta_b = arm.beta_alpha, arm.beta_beta
                    pulls, successes, escalations = arm.pulls, arm.successes, arm.escalations
                    total_reward, total_cost, total_lat = (
                        arm.total_reward,
                        arm.total_cost_usd,
                        arm.total_latency_ms,
                    )

                for i in range(_FEATURE_DIM):
                    xi = x[i]
                    b_vec[i] += r_val * xi
                    row_i = a_mat[i]
                    for j in range(_FEATURE_DIM):
                        row_i[j] += xi * x[j]

                # Discounted bounded Beta posterior prevents over-saturation over long horizons.
                decay = 0.995
                beta_a = max(1.0, beta_a * decay + r_val)
                beta_b = max(1.0, beta_b * decay + (1.0 - r_val))
                pulls += 1
                if success:
                    successes += 1
                if escalated:
                    escalations += 1
                total_reward += r_val
                total_cost += c_val
                total_lat += l_val

                a_json = json.dumps([[round(v, 8) for v in r] for r in a_mat], separators=(",", ":"))
                b_json = json.dumps([round(v, 8) for v in b_vec], separators=(",", ":"))
                self._store.execute(
                    """
                    INSERT INTO routing_bandit_arms (
                        workspace_id, arm_id, model, tier, dim,
                        a_matrix_json, b_vec_json, beta_alpha, beta_beta,
                        pulls, successes, escalations,
                        total_reward, total_cost_usd, total_latency_ms, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(workspace_id, arm_id) DO UPDATE SET
                        model = excluded.model,
                        tier = excluded.tier,
                        a_matrix_json = excluded.a_matrix_json,
                        b_vec_json = excluded.b_vec_json,
                        beta_alpha = excluded.beta_alpha,
                        beta_beta = excluded.beta_beta,
                        pulls = excluded.pulls,
                        successes = excluded.successes,
                        escalations = excluded.escalations,
                        total_reward = excluded.total_reward,
                        total_cost_usd = excluded.total_cost_usd,
                        total_latency_ms = excluded.total_latency_ms,
                        updated_at = excluded.updated_at
                    """,
                    (
                        ws,
                        aid,
                        clean_model,
                        clean_tier,
                        _FEATURE_DIM,
                        a_json,
                        b_json,
                        beta_a,
                        beta_b,
                        pulls,
                        successes,
                        escalations,
                        total_reward,
                        total_cost,
                        total_lat,
                        now,
                    ),
                )
                updated = self._store.fetchone(
                    "SELECT * FROM routing_bandit_arms WHERE workspace_id = ? AND arm_id = ?",
                    (ws, aid),
                )
                assert updated is not None
                return self._row_to_arm(updated)

    def _row_to_decision(self, row: Any) -> CascadeDecisionRecord:
        try:
            feats = json.loads(str(row["features_json"] or "[]"))
        except ValueError:
            feats = []
        return CascadeDecisionRecord(
            decision_id=str(row["decision_id"]),
            workspace_id=str(row["workspace_id"]),
            endpoint=str(row["endpoint"]),
            requested_model=str(row["requested_model"]),
            selected_arm_id=str(row["selected_arm_id"]),
            selected_model=str(row["selected_model"]),
            final_model=str(row["final_model"]),
            escalated=bool(int(row["escalated"] or 0)),
            escalation_reason=str(row["escalation_reason"] or ""),
            complexity_score=float(row["complexity_score"] or 0.0),
            complexity_bucket=str(row["complexity_bucket"] or "moderate"),
            features=[float(v) for v in feats] if isinstance(feats, list) else [],
            draft_confidence=float(row["draft_confidence"]) if row["draft_confidence"] is not None else None,
            actual_cost_usd=float(row["actual_cost_usd"] or 0.0),
            baseline_cost_usd=float(row["baseline_cost_usd"] or 0.0),
            cost_saved_usd=float(row["cost_saved_usd"] or 0.0),
            latency_ms=float(row["latency_ms"] or 0.0),
            quality_score=float(row["quality_score"]) if row["quality_score"] is not None else None,
            reward=float(row["reward"]) if row["reward"] is not None else None,
            feedback_note=str(row["feedback_note"] or ""),
            created_at=float(row["created_at"] or 0.0),
            feedback_submitted_at=(
                float(dict(row)["feedback_submitted_at"])
                if dict(row).get("feedback_submitted_at") is not None
                else None
            ),
        )

    def record_decision(self, decision: CascadeDecisionRecord) -> CascadeDecisionRecord:
        ws = _validate_workspace_id(decision.workspace_id)
        did = _validate_safe_id(decision.decision_id or f"crd_{uuid.uuid4().hex[:16]}", "decision_id")
        now = float(decision.created_at or time.time())
        feats_json = json.dumps(normalize_features(decision.features), separators=(",", ":"))
        with self._lock:
            with self._store.transaction():
                self._store.execute(
                    """
                    INSERT INTO routing_cascade_decisions (
                        decision_id, workspace_id, endpoint, requested_model,
                        selected_arm_id, selected_model, final_model,
                        escalated, escalation_reason, complexity_score, complexity_bucket,
                        features_json, draft_confidence, actual_cost_usd, baseline_cost_usd,
                        cost_saved_usd, latency_ms, quality_score, reward, feedback_note, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        did,
                        ws,
                        str(decision.endpoint or "/v1/chat/completions")[:128],
                        str(decision.requested_model or "auto")[:128],
                        _validate_safe_id(decision.selected_arm_id, "selected_arm_id"),
                        _validate_safe_id(decision.selected_model, "selected_model"),
                        _validate_safe_id(decision.final_model, "final_model"),
                        1 if decision.escalated else 0,
                        str(decision.escalation_reason or "")[:256],
                        float(decision.complexity_score),
                        str(decision.complexity_bucket or "moderate")[:32],
                        feats_json,
                        decision.draft_confidence,
                        float(decision.actual_cost_usd),
                        float(decision.baseline_cost_usd),
                        float(decision.cost_saved_usd),
                        float(decision.latency_ms),
                        decision.quality_score,
                        decision.reward,
                        str(decision.feedback_note or "")[:512],
                        now,
                    ),
                )
                cnt_row = self._store.fetchone(
                    "SELECT COUNT(*) AS cnt FROM routing_cascade_decisions WHERE workspace_id = ?",
                    (ws,),
                )
                total = int(cnt_row["cnt"] or 0) if cnt_row else 0
                if total > _MAX_DECISIONS_PER_WORKSPACE:
                    excess = total - _MAX_DECISIONS_PER_WORKSPACE
                    self._store.execute(
                        """
                        DELETE FROM routing_cascade_decisions
                        WHERE decision_id IN (
                            SELECT decision_id FROM routing_cascade_decisions
                            WHERE workspace_id = ?
                            ORDER BY created_at ASC, decision_id ASC
                            LIMIT ?
                        )
                        """,
                        (ws, excess),
                    )
                saved = self._store.fetchone(
                    "SELECT * FROM routing_cascade_decisions WHERE decision_id = ?",
                    (did,),
                )
                assert saved is not None
                return self._row_to_decision(saved)

    def get_decision(
        self,
        decision_id: str,
        *,
        workspace_id: str | None = None,
    ) -> CascadeDecisionRecord | None:
        did = str(decision_id or "").strip()
        if not did:
            return None
        with self._lock:
            if workspace_id is not None:
                ws = _validate_workspace_id(workspace_id)
                row = self._store.fetchone(
                    "SELECT * FROM routing_cascade_decisions WHERE decision_id = ? AND workspace_id = ?",
                    (did, ws),
                )
            else:
                row = self._store.fetchone(
                    "SELECT * FROM routing_cascade_decisions WHERE decision_id = ?",
                    (did,),
                )
            return self._row_to_decision(row) if row is not None else None

    def update_decision_outcome(
        self,
        decision_id: str,
        *,
        workspace_id: str,
        final_model: str,
        escalated: bool,
        escalation_reason: str,
        draft_confidence: float | None,
        actual_cost_usd: float,
        baseline_cost_usd: float,
        cost_saved_usd: float,
        latency_ms: float,
        quality_score: float | None,
        reward: float | None,
        feedback_note: str | None = None,
    ) -> CascadeDecisionRecord | None:
        ws = _validate_workspace_id(workspace_id)
        did = str(decision_id or "").strip()
        if not did:
            return None
        clean_final = _validate_safe_id(final_model, "final_model")
        with self._lock:
            with self._store.transaction():
                row = self._store.fetchone(
                    "SELECT * FROM routing_cascade_decisions WHERE decision_id = ? AND workspace_id = ?",
                    (did, ws),
                )
                if row is None:
                    return None
                note = str(feedback_note)[:512] if feedback_note is not None else str(row["feedback_note"] or "")
                self._store.execute(
                    """
                    UPDATE routing_cascade_decisions
                    SET final_model = ?, escalated = ?, escalation_reason = ?,
                        draft_confidence = ?, actual_cost_usd = ?, baseline_cost_usd = ?,
                        cost_saved_usd = ?, latency_ms = ?, quality_score = ?,
                        reward = ?, feedback_note = ?
                    WHERE decision_id = ? AND workspace_id = ?
                    """,
                    (
                        clean_final,
                        1 if escalated else 0,
                        str(escalation_reason or "")[:256],
                        draft_confidence,
                        float(actual_cost_usd),
                        float(baseline_cost_usd),
                        float(cost_saved_usd),
                        float(latency_ms),
                        quality_score,
                        reward,
                        note,
                        did,
                        ws,
                    ),
                )
                updated = self._store.fetchone(
                    "SELECT * FROM routing_cascade_decisions WHERE decision_id = ?",
                    (did,),
                )
                return self._row_to_decision(updated) if updated is not None else None

    def mark_feedback_submitted(
        self,
        decision_id: str,
        *,
        workspace_id: str,
        now: float | None = None,
    ) -> bool:
        """Atomically claim one-shot user feedback submission for *decision_id*."""
        ws = _validate_workspace_id(workspace_id)
        did = str(decision_id or "").strip()
        if not did:
            return False
        ts = float(now) if now is not None else time.time()
        with self._lock, self._store.transaction():
            cur = self._store.execute(
                """
                UPDATE routing_cascade_decisions
                SET feedback_submitted_at = ?
                WHERE decision_id = ? AND workspace_id = ? AND feedback_submitted_at IS NULL
                """,
                (ts, did, ws),
            )
            return int(getattr(cur, "rowcount", 0) or 0) > 0

    def savings_summary(
        self,
        workspace_id: str,
        *,
        window_hours: float | None = None,
        limit_recent: int = 25,
    ) -> dict[str, Any]:
        ws = _validate_workspace_id(workspace_id)
        cutoff = 0.0
        if window_hours is not None:
            wh = _validate_float(window_hours, "window_hours", minimum=0.01, maximum=87600.0)
            cutoff = time.time() - (wh * 3600.0)
        lim = _validate_int(limit_recent, "limit_recent", minimum=1, maximum=200)

        with self._lock:
            agg = self._store.fetchone(
                """
                SELECT
                    COUNT(*) AS total_decisions,
                    COALESCE(SUM(CASE WHEN escalated != 0 THEN 1 ELSE 0 END), 0) AS escalated_count,
                    COALESCE(SUM(actual_cost_usd), 0.0) AS total_actual,
                    COALESCE(SUM(baseline_cost_usd), 0.0) AS total_baseline,
                    COALESCE(SUM(cost_saved_usd), 0.0) AS total_saved,
                    COALESCE(SUM(latency_ms), 0.0) AS total_latency
                FROM routing_cascade_decisions
                WHERE workspace_id = ? AND created_at >= ?
                """,
                (ws, cutoff),
            )
            bucket_rows = self._store.fetchall(
                """
                SELECT
                    complexity_bucket AS bucket,
                    COUNT(*) AS cnt,
                    COALESCE(SUM(CASE WHEN escalated != 0 THEN 1 ELSE 0 END), 0) AS esc_cnt,
                    COALESCE(SUM(actual_cost_usd), 0.0) AS actual_cost,
                    COALESCE(SUM(cost_saved_usd), 0.0) AS cost_saved
                FROM routing_cascade_decisions
                WHERE workspace_id = ? AND created_at >= ?
                GROUP BY complexity_bucket
                """,
                (ws, cutoff),
            )
            model_rows = self._store.fetchall(
                """
                SELECT
                    final_model AS fm,
                    COUNT(*) AS cnt,
                    COALESCE(SUM(actual_cost_usd), 0.0) AS actual_cost,
                    COALESCE(SUM(cost_saved_usd), 0.0) AS cost_saved
                FROM routing_cascade_decisions
                WHERE workspace_id = ? AND created_at >= ?
                GROUP BY final_model
                """,
                (ws, cutoff),
            )
            recent_rows = self._store.fetchall(
                """
                SELECT * FROM routing_cascade_decisions
                WHERE workspace_id = ? AND created_at >= ?
                ORDER BY created_at DESC, decision_id DESC
                LIMIT ?
                """,
                (ws, cutoff, lim),
            )
            arms = self.list_arms(ws)

        total_decisions = int(agg["total_decisions"] or 0) if agg else 0
        escalated_count = int(agg["escalated_count"] or 0) if agg else 0
        total_actual = float(agg["total_actual"] or 0.0) if agg else 0.0
        total_baseline = float(agg["total_baseline"] or 0.0) if agg else 0.0
        total_saved = float(agg["total_saved"] or 0.0) if agg else 0.0
        total_latency = float(agg["total_latency"] or 0.0) if agg else 0.0

        by_bucket: dict[str, dict[str, Any]] = {
            str(r["bucket"] or "moderate"): {
                "count": int(r["cnt"] or 0),
                "escalated": int(r["esc_cnt"] or 0),
                "actual_cost_usd": float(r["actual_cost"] or 0.0),
                "cost_saved_usd": float(r["cost_saved"] or 0.0),
            }
            for r in bucket_rows
        }
        by_final_model: dict[str, dict[str, Any]] = {
            str(r["fm"] or ""): {
                "count": int(r["cnt"] or 0),
                "actual_cost_usd": float(r["actual_cost"] or 0.0),
                "cost_saved_usd": float(r["cost_saved"] or 0.0),
            }
            for r in model_rows
        }
        recent = [self._row_to_decision(r).to_dict() for r in recent_rows]

        savings_pct = (total_saved / total_baseline * 100.0) if total_baseline > 0.0 else 0.0
        avg_latency = (total_latency / total_decisions) if total_decisions > 0 else 0.0
        escalation_rate = (escalated_count / total_decisions) if total_decisions > 0 else 0.0
        return {
            "workspace_id": ws,
            "total_decisions": total_decisions,
            "escalated_count": escalated_count,
            "escalation_rate": round(escalation_rate, 4),
            "actual_cost_usd": round(total_actual, 6),
            "baseline_cost_usd": round(total_baseline, 6),
            "cost_saved_usd": round(total_saved, 6),
            "savings_percent": round(savings_pct, 2),
            "avg_latency_ms": round(avg_latency, 2),
            "by_complexity_bucket": by_bucket,
            "by_final_model": by_final_model,
            "arms": [a.summary() for a in arms],
            "recent_decisions": recent,
        }

    def purge_workspace(self, workspace_id: str) -> int:
        ws = _validate_workspace_id(workspace_id, allow_wildcard=True)
        removed = 0
        with self._lock:
            with self._store.transaction():
                for tbl in (
                    "routing_cascade_decisions",
                    "routing_bandit_arms",
                    "routing_cascade_policies",
                ):
                    cur = self._store.execute(f"DELETE FROM {tbl} WHERE workspace_id = ?", (ws,))
                    removed += int(cur.rowcount or 0)
            self._policies.pop(ws, None)
            self._bump_remote_version()
        return removed


_STORE_LOCK = threading.Lock()
_DEFAULT_STORE: BanditRoutingStore | None = None


def get_bandit_routing_store() -> BanditRoutingStore:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = BanditRoutingStore()
        return _DEFAULT_STORE


def reset_bandit_routing_store() -> None:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is not None:
            _DEFAULT_STORE.close()
            _DEFAULT_STORE = None


__all__ = [
    "BanditArmState",
    "BanditRoutingStore",
    "CascadeDecisionRecord",
    "CascadeRoutingPolicy",
    "CascadeTierArm",
    "TIER_RANK",
    "VALID_ALGORITHMS",
    "VALID_TIERS",
    "get_bandit_routing_store",
    "normalize_features",
    "reset_bandit_routing_store",
    "validate_tier_arms",
]
