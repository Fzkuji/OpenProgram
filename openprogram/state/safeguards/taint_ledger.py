"""Persistent dataflow-taint ledger and policy store for zero-trust provenance tracking."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any, Literal, Mapping
from urllib.parse import urlsplit

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)
from openprogram.state.secrets.removal import SECRET_ASSIGNMENT_PATTERNS, SECRET_PATTERNS

_log = logging.getLogger(__name__)

TaintTier = Literal[
    "trusted_owner",
    "workspace_file",
    "untrusted_external",
    "secret_bearing",
    "suspicious_injection",
]

SinkName = Literal[
    "network_egress",
    "shell_exec",
    "mcp_write",
    "a2a_send",
    "file_write_external",
    "credential_use",
]

PolicyAction = Literal["allow", "ask", "deny"]

TIER_RANK: dict[str, int] = {
    "trusted_owner": 0,
    "workspace_file": 1,
    "untrusted_external": 2,
    "secret_bearing": 3,
    "suspicious_injection": 4,
}

VALID_TIERS = frozenset(TIER_RANK)
VALID_SINKS = frozenset({
    "network_egress",
    "shell_exec",
    "mcp_write",
    "a2a_send",
    "file_write_external",
    "credential_use",
})
VALID_ACTIONS = frozenset({"allow", "ask", "deny"})

_MAX_SOURCES = 32
_MAX_PATTERNS = 32
_MAX_FINGERPRINTS = 128
_MAX_EXTRACT_CHARS = 128 * 1024

_URL_RE = re.compile(r"https?://[^\s<>\"'`)\]}]+", re.I)
_CMD_SNIPPET_RE = re.compile(
    r"\b(?:curl|wget|nc|ncat|ssh|scp|rsync|irm|iwr|invoke-restmethod|invoke-webrequest|bash\s+-c|sh\s+-c|python[0-9.]*\s+-c)\b[^\n;|&]{0,180}",
    re.I,
)
_JWT_TOKEN_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")

_TAINT_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create session_taint_labels and taint_policy_rules tables",
        sql_sqlite="""
            CREATE TABLE IF NOT EXISTS session_taint_labels (
                session_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                org_id TEXT,
                tier TEXT NOT NULL DEFAULT 'trusted_owner',
                tainted INTEGER NOT NULL DEFAULT 0,
                suspicious INTEGER NOT NULL DEFAULT 0,
                secret_bearing INTEGER NOT NULL DEFAULT 0,
                sources_json TEXT NOT NULL DEFAULT '[]',
                patterns_json TEXT NOT NULL DEFAULT '[]',
                fingerprints_json TEXT NOT NULL DEFAULT '[]',
                origins_json TEXT NOT NULL DEFAULT '[]',
                inherited_from TEXT,
                observation_count INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_taint_sessions_ws_tier
                ON session_taint_labels(workspace_id, tier, updated_at DESC);

            CREATE TABLE IF NOT EXISTS taint_policy_rules (
                scope_key TEXT PRIMARY KEY,
                scope_type TEXT NOT NULL,
                scope_id TEXT NOT NULL,
                policy_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_taint_policy_scope
                ON taint_policy_rules(scope_type, scope_id);
        """,
        sql_postgres="""
            CREATE TABLE IF NOT EXISTS session_taint_labels (
                session_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                org_id TEXT,
                tier TEXT NOT NULL DEFAULT 'trusted_owner',
                tainted INTEGER NOT NULL DEFAULT 0,
                suspicious INTEGER NOT NULL DEFAULT 0,
                secret_bearing INTEGER NOT NULL DEFAULT 0,
                sources_json TEXT NOT NULL DEFAULT '[]',
                patterns_json TEXT NOT NULL DEFAULT '[]',
                fingerprints_json TEXT NOT NULL DEFAULT '[]',
                origins_json TEXT NOT NULL DEFAULT '[]',
                inherited_from TEXT,
                observation_count INTEGER NOT NULL DEFAULT 0,
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_taint_sessions_ws_tier
                ON session_taint_labels(workspace_id, tier, updated_at DESC);

            CREATE TABLE IF NOT EXISTS taint_policy_rules (
                scope_key TEXT PRIMARY KEY,
                scope_type TEXT NOT NULL,
                scope_id TEXT NOT NULL,
                policy_json TEXT NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_taint_policy_scope
                ON taint_policy_rules(scope_type, scope_id);
        """,
    ),
)


def tier_rank(tier: str | None) -> int:
    """Return numeric severity rank on the provenance lattice (0..4)."""
    return TIER_RANK.get(str(tier or "").strip(), 0)


def max_tier(a: str | None, b: str | None) -> TaintTier:
    """Return the higher-severity taint tier between *a* and *b*."""
    ta = str(a or "trusted_owner").strip()
    tb = str(b or "trusted_owner").strip()
    if ta not in VALID_TIERS:
        ta = "trusted_owner"
    if tb not in VALID_TIERS:
        tb = "trusted_owner"
    chosen = ta if TIER_RANK[ta] >= TIER_RANK[tb] else tb
    return chosen  # type: ignore[return-value]


def normalize_command_fingerprint(command: str) -> str:
    """Normalize whitespace and return a 16-hex SHA-256 command hash."""
    collapsed = " ".join(str(command or "").strip().split()).lower()
    return hashlib.sha256(collapsed.encode("utf-8", errors="ignore")).hexdigest()[:16]


def hash_secret_candidate(value: str) -> str:
    """Hash a candidate secret string into an opaque 16-hex SHA-256 prefix."""
    return hashlib.sha256(str(value or "").encode("utf-8", errors="ignore")).hexdigest()[:16]


def _extract_secret_values(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    sample = text[:_MAX_EXTRACT_CHARS]
    for pat in SECRET_PATTERNS:
        for m in pat.finditer(sample):
            val = m.group(0).strip()
            if len(val) >= 8 and val not in seen:
                seen.add(val)
                found.append(val)
    for pat in SECRET_ASSIGNMENT_PATTERNS:
        for m in pat.finditer(sample):
            if m.lastindex and m.lastindex >= 1:
                val = m.group(1).strip()
            else:
                val = m.group(0).strip()
            if len(val) >= 8 and val not in seen:
                seen.add(val)
                found.append(val)
    for m in _JWT_TOKEN_RE.finditer(sample):
        val = m.group(0).strip()
        if len(val) >= 24 and val not in seen:
            seen.add(val)
            found.append(val)
    return found


def contains_secret_material(text: str) -> bool:
    """Return True if *text* matches any credential, API key, token assignment, or JWT pattern."""
    if not text:
        return False
    sample = text[:_MAX_EXTRACT_CHARS]
    if _JWT_TOKEN_RE.search(sample):
        return True
    for pat in SECRET_PATTERNS:
        if pat.search(sample):
            return True
    for pat in SECRET_ASSIGNMENT_PATTERNS:
        if pat.search(sample):
            return True
    return False


def extract_taint_fingerprints(
    text: str,
    *,
    source: str = "",
    origin: str = "",
    max_items: int = 64,
) -> tuple[dict[str, str], ...]:
    """Extract normalized non-secret URL/domain/command fingerprints and SHA-256 secret hashes.

    Raw plaintext secrets are NEVER returned or stored — only 16-hex SHA-256 digests.
    """
    items: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    cap = max(1, min(int(max_items), _MAX_FINGERPRINTS))

    def _add(kind: str, value: str) -> None:
        if len(items) >= cap or not value:
            return
        k = (kind, value)
        if k in seen:
            return
        seen.add(k)
        entry: dict[str, str] = {"kind": kind, "value": value}
        if source:
            entry["source"] = source[:64]
        items.append(entry)

    combined = f"{origin}\n{text[:_MAX_EXTRACT_CHARS]}" if origin else text[:_MAX_EXTRACT_CHARS]
    for match in _URL_RE.finditer(combined):
        raw_url = match.group(0).rstrip(".,;:")
        try:
            parts = urlsplit(raw_url)
        except ValueError:
            continue
        host = (parts.hostname or "").strip().lower()
        if not host:
            continue
        scheme = parts.scheme.lower() or "https"
        port = f":{parts.port}" if parts.port else ""
        norm_path = parts.path or ""
        norm_url = f"{scheme}://{host}{port}{norm_path}"[:256]
        _add("url", norm_url)
        if "." in host or host == "localhost":
            _add("domain", host)

    if text:
        sample = text[:_MAX_EXTRACT_CHARS]
        for match in _CMD_SNIPPET_RE.finditer(sample):
            snippet = match.group(0).strip()
            if len(snippet) >= 6:
                _add("cmd_hash", normalize_command_fingerprint(snippet))
        for secret_val in _extract_secret_values(sample):
            _add("secret_hash", hash_secret_candidate(secret_val))

    return tuple(items)


def _default_sink_actions() -> dict[str, PolicyAction]:
    return {
        "network_egress": "ask",
        "shell_exec": "ask",
        "mcp_write": "ask",
        "a2a_send": "ask",
        "file_write_external": "ask",
        "credential_use": "deny",
    }


@dataclass(frozen=True)
class TaintSinkPolicy:
    """Org/workspace configurable policy governing dataflow-taint sink enforcement."""

    enabled: bool = False
    enforce_in_bypass: bool = False
    inherit_to_subagents: bool = True
    inherit_to_workflows: bool = True
    block_secret_egress: bool = True
    sink_actions: dict[str, PolicyAction] = field(default_factory=_default_sink_actions)

    def __post_init__(self) -> None:
        merged = _default_sink_actions()
        if isinstance(self.sink_actions, Mapping):
            for k, v in self.sink_actions.items():
                ks = str(k).strip()
                vs = str(v).strip().lower()
                if ks in VALID_SINKS and vs in VALID_ACTIONS:
                    merged[ks] = vs  # type: ignore[assignment]
        object.__setattr__(self, "sink_actions", merged)

    def action_for(self, sink: str) -> PolicyAction:
        return self.sink_actions.get(sink, "ask")

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "enforce_in_bypass": bool(self.enforce_in_bypass),
            "inherit_to_subagents": bool(self.inherit_to_subagents),
            "inherit_to_workflows": bool(self.inherit_to_workflows),
            "block_secret_egress": bool(self.block_secret_egress),
            "sink_actions": dict(self.sink_actions),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "TaintSinkPolicy":
        if not isinstance(raw, Mapping):
            raise ValueError("taint policy must be an object")
        sink_actions = _default_sink_actions()
        if "sink_actions" in raw and raw.get("sink_actions") is not None:
            raw_sinks = raw.get("sink_actions")
            if not isinstance(raw_sinks, Mapping):
                raise ValueError("sink_actions must be an object")
            for k, v in raw_sinks.items():
                ks = str(k).strip()
                vs = str(v).strip().lower()
                if ks not in VALID_SINKS:
                    raise ValueError(f"unsupported taint sink: {ks!r}")
                if vs not in VALID_ACTIONS:
                    raise ValueError(f"unsupported taint policy action {vs!r} for sink {ks!r}")
                sink_actions[ks] = vs  # type: ignore[assignment]
        return cls(
            enabled=bool(raw.get("enabled", True)),
            enforce_in_bypass=bool(raw.get("enforce_in_bypass", True)),
            inherit_to_subagents=bool(raw.get("inherit_to_subagents", True)),
            inherit_to_workflows=bool(raw.get("inherit_to_workflows", True)),
            block_secret_egress=bool(raw.get("block_secret_egress", True)),
            sink_actions=sink_actions,
        )


@dataclass(frozen=True)
class SessionTaintRecord:
    """Persisted cumulative dataflow-taint state for a single session."""

    session_id: str
    workspace_id: str
    org_id: str | None
    tier: TaintTier
    tainted: bool
    suspicious: bool
    secret_bearing: bool
    sources: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    fingerprints: tuple[dict[str, str], ...] = ()
    origins: tuple[str, ...] = ()
    inherited_from: str | None = None
    observation_count: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _merge_unique_str(existing: list[str], additions: Any, *, cap: int) -> list[str]:
    out = list(existing)
    seen = set(out)
    for item in additions or ():
        s = str(item or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
            if len(out) >= cap:
                break
    return out[:cap]


def _merge_fingerprints(
    existing: list[dict[str, str]],
    additions: Any,
    *,
    cap: int = _MAX_FINGERPRINTS,
) -> list[dict[str, str]]:
    out = list(existing)
    seen = {(str(item.get("kind") or ""), str(item.get("value") or "")) for item in out}
    for raw in additions or ():
        if not isinstance(raw, Mapping):
            continue
        kind = str(raw.get("kind") or "").strip()
        val = str(raw.get("value") or "").strip()
        if not kind or not val:
            continue
        key = (kind, val)
        if key in seen:
            continue
        seen.add(key)
        entry: dict[str, str] = {"kind": kind, "value": val}
        if raw.get("source"):
            entry["source"] = str(raw["source"])[:64]
        out.append(entry)
        if len(out) >= cap:
            break
    return out[:cap]


class TaintLedgerStore:
    """Thread-safe RelationalStore for session dataflow-taint labels and sink policies."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        resolved = db_path or (get_state_dir() / "audit" / "taint_ledger.sqlite")
        self.db_path = resolved
        if store is not None:
            self._store = store
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            self._store = open_relational_store("taint_ledger", resolved)
        self._store.apply_migrations("taint_ledger", _TAINT_MIGRATIONS)

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _row_to_record(row: Any) -> SessionTaintRecord:
        try:
            sources = tuple(str(x) for x in json.loads(str(row["sources_json"] or "[]")))
        except (TypeError, ValueError):
            sources = ()
        try:
            patterns = tuple(str(x) for x in json.loads(str(row["patterns_json"] or "[]")))
        except (TypeError, ValueError):
            patterns = ()
        try:
            fps = tuple(
                dict(x) for x in json.loads(str(row["fingerprints_json"] or "[]"))
                if isinstance(x, dict)
            )
        except (TypeError, ValueError):
            fps = ()
        try:
            origins = tuple(str(x) for x in json.loads(str(row["origins_json"] or "[]")))
        except (TypeError, ValueError):
            origins = ()
        tier_val = str(row["tier"] or "trusted_owner")
        if tier_val not in VALID_TIERS:
            tier_val = "trusted_owner"
        return SessionTaintRecord(
            session_id=str(row["session_id"]),
            workspace_id=str(row["workspace_id"] or "default"),
            org_id=str(row["org_id"]) if row["org_id"] else None,
            tier=tier_val,  # type: ignore[arg-type]
            tainted=bool(row["tainted"]),
            suspicious=bool(row["suspicious"]),
            secret_bearing=bool(row["secret_bearing"]),
            sources=sources,
            patterns=patterns,
            fingerprints=fps,
            origins=origins,
            inherited_from=str(row["inherited_from"]) if row["inherited_from"] else None,
            observation_count=int(row["observation_count"] or 0),
            created_at=float(row["created_at"] or 0.0),
            updated_at=float(row["updated_at"] or 0.0),
        )

    def record_observation(
        self,
        session_id: str,
        *,
        tier: str,
        source_tool: str = "",
        origin: str = "",
        patterns: tuple[str, ...] | list[str] = (),
        fingerprints: tuple[dict[str, str], ...] | list[dict[str, str]] = (),
        secret_bearing: bool = False,
        workspace_id: str | None = None,
        org_id: str | None = None,
        inherited_from: str | None = None,
    ) -> SessionTaintRecord:
        """Atomically record and monotonically elevate taint state for *session_id*."""
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id is required")
        ws_clean = str(workspace_id or "default").strip() or "default"
        org_clean = str(org_id).strip() if isinstance(org_id, str) and org_id.strip() else None
        obs_tier = max_tier("trusted_owner", tier)
        is_suspicious = obs_tier == "suspicious_injection"
        is_secret = bool(secret_bearing or obs_tier == "secret_bearing")
        is_tainted = tier_rank(obs_tier) >= TIER_RANK["untrusted_external"] or is_secret or is_suspicious
        now = time.time()

        with self._lock, self._store.transaction():
            init_sources = _merge_unique_str([], [source_tool] if source_tool else [], cap=_MAX_SOURCES)
            init_pats = _merge_unique_str([], patterns, cap=_MAX_PATTERNS)
            init_fps = _merge_fingerprints([], fingerprints, cap=_MAX_FINGERPRINTS)
            init_origins = _merge_unique_str([], [origin[:200]] if origin else [], cap=_MAX_SOURCES)
            inserted = self._store.execute(
                """
                INSERT INTO session_taint_labels (
                    session_id, workspace_id, org_id, tier, tainted, suspicious,
                    secret_bearing, sources_json, patterns_json, fingerprints_json,
                    origins_json, inherited_from, observation_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(session_id) DO NOTHING
                """,
                (
                    sid,
                    ws_clean,
                    org_clean,
                    obs_tier,
                    int(is_tainted),
                    int(is_suspicious),
                    int(is_secret),
                    json.dumps(init_sources),
                    json.dumps(init_pats),
                    json.dumps(init_fps),
                    json.dumps(init_origins),
                    inherited_from,
                    now,
                    now,
                ),
            )
            if int(getattr(inserted, "rowcount", 0) or 0) == 0:
                lock_sql = "SELECT * FROM session_taint_labels WHERE session_id = ?"
                if self.dialect == "postgres":
                    lock_sql += " FOR UPDATE"
                row = self._store.fetchone(lock_sql, (sid,))
                if row is not None:
                    cur = self._row_to_record(row)
                    new_tier = max_tier(cur.tier, obs_tier)
                    new_susp = cur.suspicious or is_suspicious or new_tier == "suspicious_injection"
                    new_sec = cur.secret_bearing or is_secret or new_tier == "secret_bearing"
                    new_tainted = cur.tainted or is_tainted
                    new_ws = ws_clean if ws_clean != "default" else cur.workspace_id
                    new_org = org_clean or cur.org_id
                    sources = _merge_unique_str(list(cur.sources), [source_tool] if source_tool else [], cap=_MAX_SOURCES)
                    pats = _merge_unique_str(list(cur.patterns), patterns, cap=_MAX_PATTERNS)
                    fps = _merge_fingerprints(list(cur.fingerprints), fingerprints, cap=_MAX_FINGERPRINTS)
                    origins = _merge_unique_str(list(cur.origins), [origin[:200]] if origin else [], cap=_MAX_SOURCES)
                    inh = cur.inherited_from or inherited_from
                    self._store.execute(
                        """
                        UPDATE session_taint_labels
                        SET workspace_id = ?, org_id = ?, tier = ?, tainted = ?, suspicious = ?,
                            secret_bearing = ?, sources_json = ?, patterns_json = ?, fingerprints_json = ?,
                            origins_json = ?, inherited_from = ?, observation_count = observation_count + 1,
                            updated_at = ?
                        WHERE session_id = ?
                        """,
                        (
                            new_ws,
                            new_org,
                            new_tier,
                            int(new_tainted),
                            int(new_susp),
                            int(new_sec),
                            json.dumps(sources),
                            json.dumps(pats),
                            json.dumps(fps),
                            json.dumps(origins),
                            inh,
                            now,
                            sid,
                        ),
                    )
            fresh = self._store.fetchone(
                "SELECT * FROM session_taint_labels WHERE session_id = ?",
                (sid,),
            )
            assert fresh is not None
            return self._row_to_record(fresh)

    def get_session(self, session_id: str) -> SessionTaintRecord | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM session_taint_labels WHERE session_id = ?",
                (sid,),
            )
            return self._row_to_record(row) if row is not None else None

    def clear_session(self, session_id: str) -> bool:
        sid = str(session_id or "").strip()
        if not sid:
            return False
        with self._lock, self._store.transaction():
            cur = self._store.execute(
                "DELETE FROM session_taint_labels WHERE session_id = ?",
                (sid,),
            )
            return int(getattr(cur, "rowcount", 0) or 0) > 0

    def list_sessions(
        self,
        *,
        workspace_id: str | None = None,
        min_tier: str | None = None,
        limit: int = 100,
    ) -> list[SessionTaintRecord]:
        cap = max(1, min(int(limit), 500))
        min_r = tier_rank(min_tier) if min_tier else 0
        with self._lock:
            if workspace_id:
                rows = self._store.fetchall(
                    "SELECT * FROM session_taint_labels WHERE workspace_id = ? ORDER BY updated_at DESC LIMIT ?",
                    (workspace_id, cap),
                )
            else:
                rows = self._store.fetchall(
                    "SELECT * FROM session_taint_labels ORDER BY updated_at DESC LIMIT ?",
                    (cap,),
                )
        records = [self._row_to_record(r) for r in rows]
        if min_r > 0:
            records = [r for r in records if tier_rank(r.tier) >= min_r]
        return records

    def inherit_taint(
        self,
        parent_session_id: str,
        child_session_id: str,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
    ) -> SessionTaintRecord | None:
        """Propagate cumulative taint monotonically from parent to child session."""
        parent_id = str(parent_session_id or "").strip()
        child_id = str(child_session_id or "").strip()
        if not parent_id or not child_id or parent_id == child_id:
            return self.get_session(child_id) if child_id else None
        parent = self.get_session(parent_id)
        if parent is None or not (parent.tainted or parent.suspicious or parent.secret_bearing):
            return self.get_session(child_id)
        eff_ws = workspace_id or parent.workspace_id
        eff_org = org_id or parent.org_id
        with self._lock, self._store.transaction():
            merged = self.record_observation(
                child_id,
                tier=parent.tier,
                source_tool="",
                origin="",
                patterns=parent.patterns,
                fingerprints=parent.fingerprints,
                secret_bearing=parent.secret_bearing,
                workspace_id=eff_ws,
                org_id=eff_org,
                inherited_from=parent_id,
            )
            # Merge all parent sources & origins cleanly as well
            all_sources = _merge_unique_str(list(merged.sources), parent.sources, cap=_MAX_SOURCES)
            all_origins = _merge_unique_str(list(merged.origins), parent.origins, cap=_MAX_SOURCES)
            self._store.execute(
                """
                UPDATE session_taint_labels
                SET sources_json = ?, origins_json = ?, tainted = ?, suspicious = ?,
                    secret_bearing = ?, inherited_from = ?
                WHERE session_id = ?
                """,
                (
                    json.dumps(all_sources),
                    json.dumps(all_origins),
                    int(merged.tainted or parent.tainted),
                    int(merged.suspicious or parent.suspicious),
                    int(merged.secret_bearing or parent.secret_bearing),
                    merged.inherited_from or parent_id,
                    child_id,
                ),
            )
            fresh = self._store.fetchone(
                "SELECT * FROM session_taint_labels WHERE session_id = ?",
                (child_id,),
            )
            assert fresh is not None
            return self._row_to_record(fresh)

    @staticmethod
    def _scope_key(scope_type: str, scope_id: str) -> str:
        st = str(scope_type or "workspace").strip().lower()
        sid = str(scope_id or "default").strip() or ("global" if st == "global" else "default")
        if st not in {"global", "org", "workspace"}:
            raise ValueError(f"unsupported policy scope_type: {scope_type!r}")
        if st == "global":
            sid = "global"
        return f"{st}:{sid}"

    def set_policy(
        self,
        policy: TaintSinkPolicy | Mapping[str, Any],
        *,
        scope_type: str = "workspace",
        scope_id: str = "default",
    ) -> TaintSinkPolicy:
        parsed = policy if isinstance(policy, TaintSinkPolicy) else TaintSinkPolicy.from_dict(policy)
        key = self._scope_key(scope_type, scope_id)
        st, _, sid = key.partition(":")
        now = time.time()
        with self._lock, self._store.transaction():
            self._store.execute(
                """
                INSERT INTO taint_policy_rules (scope_key, scope_type, scope_id, policy_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    policy_json = excluded.policy_json,
                    updated_at = excluded.updated_at
                """,
                (key, st, sid, json.dumps(parsed.to_dict()), now),
            )
        return parsed

    def get_policy(
        self,
        *,
        org_id: str | None = None,
        workspace_id: str | None = None,
    ) -> TaintSinkPolicy:
        """Resolve most specific policy: workspace -> org -> global -> default."""
        candidates: list[str] = []
        if workspace_id and str(workspace_id).strip():
            candidates.append(f"workspace:{str(workspace_id).strip()}")
        if org_id and str(org_id).strip():
            candidates.append(f"org:{str(org_id).strip()}")
        candidates.append("global:global")
        with self._lock:
            for key in candidates:
                row = self._store.fetchone(
                    "SELECT policy_json FROM taint_policy_rules WHERE scope_key = ?",
                    (key,),
                )
                if row is not None:
                    try:
                        return TaintSinkPolicy.from_dict(json.loads(str(row["policy_json"] or "{}")))
                    except Exception:
                        _log.warning("ignoring malformed taint policy row %s", key, exc_info=True)
        return TaintSinkPolicy()

    def list_policies(
        self,
        *,
        org_id: str | None = None,
        workspace_id: str | None = None,
        strict_scope: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._store.fetchall(
                "SELECT scope_key, scope_type, scope_id, policy_json, updated_at "
                "FROM taint_policy_rules ORDER BY updated_at DESC"
            )
        out: list[dict[str, Any]] = []
        for r in rows:
            st = str(r["scope_type"])
            sid = str(r["scope_id"])
            if strict_scope:
                if workspace_id is not None:
                    if not (st == "workspace" and sid == workspace_id):
                        continue
                elif org_id is not None:
                    if st == "org":
                        if sid != org_id:
                            continue
                    elif st == "workspace":
                        from openprogram.state.org_hierarchy import workspace_belongs_to_org

                        if not workspace_belongs_to_org(sid, org_id):
                            continue
                    else:
                        continue
            else:
                if workspace_id and st == "workspace" and sid != workspace_id:
                    continue
                if org_id and st == "org" and sid != org_id:
                    continue
            try:
                pol = TaintSinkPolicy.from_dict(json.loads(str(r["policy_json"] or "{}")))
            except Exception:
                continue
            out.append({
                "scope_key": str(r["scope_key"]),
                "scope_type": st,
                "scope_id": sid,
                "policy": pol.to_dict(),
                "updated_at": float(r["updated_at"]),
            })
        return out

    def purge_workspace(self, workspace_id: str, *, dry_run: bool = False) -> dict[str, int]:
        """Purge workspace session taint labels and workspace-scoped taint policies."""
        ws = str(workspace_id or "").strip()
        if not ws:
            raise ValueError("workspace_id is required")
        with self._lock, self._store.transaction():
            sess_cnt = int(
                (self._store.fetchone("SELECT COUNT(*) AS c FROM session_taint_labels WHERE workspace_id = ?", (ws,)) or {"c": 0})["c"]
            )
            pol_cnt = int(
                (
                    self._store.fetchone(
                        "SELECT COUNT(*) AS c FROM taint_policy_rules WHERE scope_type = 'workspace' AND scope_id = ?",
                        (ws,),
                    )
                    or {"c": 0}
                )["c"]
            )
            if not dry_run:
                self._store.execute("DELETE FROM session_taint_labels WHERE workspace_id = ?", (ws,))
                self._store.execute(
                    "DELETE FROM taint_policy_rules WHERE scope_type = 'workspace' AND scope_id = ?",
                    (ws,),
                )
        return {"sessions": sess_cnt, "policies": pol_cnt}


_LEDGER_LOCK = threading.Lock()
_DEFAULT_LEDGER: TaintLedgerStore | None = None
_DEFAULT_LEDGER_STATE_DIR: str | None = None


def get_taint_ledger() -> TaintLedgerStore:
    """Return process singleton TaintLedgerStore, rebinding automatically if state dir changes."""
    global _DEFAULT_LEDGER, _DEFAULT_LEDGER_STATE_DIR
    cur_dir = str(get_state_dir())
    with _LEDGER_LOCK:
        if _DEFAULT_LEDGER is not None and _DEFAULT_LEDGER_STATE_DIR != cur_dir:
            try:
                _DEFAULT_LEDGER.close()
            except Exception:
                _log.debug("failed closing stale taint ledger store", exc_info=True)
            _DEFAULT_LEDGER = None
        if _DEFAULT_LEDGER is None:
            _DEFAULT_LEDGER = TaintLedgerStore()
            _DEFAULT_LEDGER_STATE_DIR = cur_dir
        return _DEFAULT_LEDGER


def has_taint_ledger_store() -> bool:
    """Return True if a taint ledger store is loaded or persisted for the current state dir."""
    cur_dir = str(get_state_dir())
    return (
        (_DEFAULT_LEDGER is not None and _DEFAULT_LEDGER_STATE_DIR == cur_dir)
        or configured_relational_dialect() == "postgres"
        or (get_state_dir() / "audit" / "taint_ledger.sqlite").exists()
    )


def resolve_taint_policy(
    *,
    org_id: str | None = None,
    workspace_id: str | None = None,
) -> TaintSinkPolicy:
    """Resolve effective taint policy without creating an uninitialized SQLite store."""
    if not has_taint_ledger_store():
        return TaintSinkPolicy()
    return get_taint_ledger().get_policy(org_id=org_id, workspace_id=workspace_id)


def reset_taint_ledger() -> None:
    """Close and clear the cached TaintLedgerStore singleton."""
    global _DEFAULT_LEDGER, _DEFAULT_LEDGER_STATE_DIR
    with _LEDGER_LOCK:
        old = _DEFAULT_LEDGER
        _DEFAULT_LEDGER = None
        _DEFAULT_LEDGER_STATE_DIR = None
    if old is not None:
        old.close()


__all__ = [
    "PolicyAction",
    "SessionTaintRecord",
    "SinkName",
    "TIER_RANK",
    "TaintLedgerStore",
    "TaintSinkPolicy",
    "TaintTier",
    "VALID_ACTIONS",
    "VALID_SINKS",
    "VALID_TIERS",
    "contains_secret_material",
    "extract_taint_fingerprints",
    "get_taint_ledger",
    "has_taint_ledger_store",
    "hash_secret_candidate",
    "max_tier",
    "normalize_command_fingerprint",
    "reset_taint_ledger",
    "resolve_taint_policy",
    "tier_rank",
]
