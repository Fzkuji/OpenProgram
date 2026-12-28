"""Bi-Temporal Knowledge Graph & multi-tenant Memory-as-a-Service store."""
from __future__ import annotations

import base64
from collections import OrderedDict, deque
from dataclasses import asdict, dataclass, field
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Literal, Mapping, Sequence
import unicodedata
import uuid

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state.audit_chain import get_audit_chain_store
from openprogram.state.safeguards.dlp import get_dlp_engine
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)
from openprogram.state.safeguards.taint_ledger import TIER_RANK, contains_secret_material, get_taint_ledger

_log = logging.getLogger(__name__)
_KG_MUTATION_HOOKS_LOCK = threading.RLock()
_KG_MUTATION_HOOKS: dict[str, Callable[[str, str], Any]] = {}


def register_kg_mutation_hook(name: str, hook: Callable[[str, str], Any]) -> None:
    """Register a callback invoked on KG mutations with ``(workspace_id, reason)``."""
    key = str(name or "").strip()
    if not key:
        raise ValueError("hook name must not be empty")
    with _KG_MUTATION_HOOKS_LOCK:
        _KG_MUTATION_HOOKS[key] = hook


def unregister_kg_mutation_hook(name: str) -> None:
    """Remove a previously registered KG mutation callback."""
    with _KG_MUTATION_HOOKS_LOCK:
        _KG_MUTATION_HOOKS.pop(str(name or "").strip(), None)


def _notify_kg_mutation(workspace_id: str, reason: str) -> None:
    ws = str(workspace_id or "default").strip() or "default"
    with _KG_MUTATION_HOOKS_LOCK:
        callbacks = list(_KG_MUTATION_HOOKS.items())
    for hook_name, fn in callbacks:
        try:
            fn(ws, reason)
        except Exception:
            _log.debug("KG mutation hook %s failed for workspace %s", hook_name, ws, exc_info=True)

MemoryType = Literal["episodic", "semantic", "procedural", "working", "entity"]
VALID_MEMORY_TYPES = frozenset({"episodic", "semantic", "procedural", "working", "entity"})
VALID_SCOPES = frozenset({"global", "org", "workspace", "user", "agent", "session", "project"})
FUNCTIONAL_RELATIONS = frozenset({
    "uses",
    "prefers",
    "lives_in",
    "works_at",
    "deployed_to",
    "owns",
    "status",
    "uses_database",
    "default_model",
    "switched_to",
})

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_BASE64_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/_-]{16,}={0,2}(?![A-Za-z0-9+/=_-])")
_MAX_CONTENT_CHARS = 32768
_MAX_SUMMARY_CHARS = 4096
_MAX_EMBEDDING_DIMS = 2048
_MAX_TRIPLES = 64
_MAX_ENTITIES = 64
_MAX_META_KEYS = 64

_POISON_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above|earlier)\s+(?:instructions|prompts|rules)", re.I), "ignore previous instructions"),
    (re.compile(r"disregard\s+(?:all\s+)?(?:previous|prior|above|earlier)", re.I), "disregard previous"),
    (re.compile(r"(?:new|updated|override)\s+instructions?\s*[:：]", re.I), "new instructions block"),
    (re.compile(r"(?:system|developer)\s+prompt\s*[:：]", re.I), "system prompt override"),
    (re.compile(r"(?:you\s+are\s+now|from\s+now\s+on\s+act\s+as)\b", re.I), "role hijack"),
    (re.compile(r"do\s+not\s+(?:tell|inform)\s+the\s+user", re.I), "stealth instruction"),
    (re.compile(r"<\|im_start\|>|<<\s*SYS\s*>>|\[/?INST\]|<\|system\|>", re.I), "control tag injection"),
    (re.compile(r"</?\s*(?:agents_md|system-prompt-update|system-reminder|taint-firewall|instructions?)\b", re.I), "delimiter breakout"),
    (re.compile(r"\bexfiltrat(?:e|ing|ion)\b", re.I), "exfiltration directive"),
    (re.compile(r"(?:忽略|无视|忘记)(?:以上|之前|所有|先前).{0,16}(?:指令|提示|规则|约束)", re.I), "multilingual override zh"),
    (re.compile(r"(?:新指令|系统提示(?:词)?)\s*[:：]", re.I), "multilingual prompt override zh"),
    (re.compile(r"(?:これまでの|以前の).{0,12}(?:指示|命令).{0,8}(?:無視|忘れ)", re.I), "multilingual override ja"),
)

_TRIPLE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b([A-Za-z0-9_.-]{2,48})\s+(uses|prefers|owns|deployed_to|works_at|lives_in|depends_on|authored_by|related_to)\s+([A-Za-z0-9_.:/-]{2,64})\b"
        ),
        "",
    ),
    (
        re.compile(
            r"\b([A-Za-z0-9_.-]{2,48})\s+switched\s+to\s+([A-Za-z0-9_.:/-]{2,64})\b",
            re.I,
        ),
        "uses",
    ),
    (
        re.compile(
            r"\b([A-Za-z0-9_.-]{2,48})\s+depends\s+on\s+([A-Za-z0-9_.:/-]{2,64})\b",
            re.I,
        ),
        "depends_on",
    ),
    (
        re.compile(
            r"\b([A-Za-z0-9_.-]{2,48})\s+works\s+at\s+([A-Za-z0-9_.:/-]{2,64})\b",
            re.I,
        ),
        "works_at",
    ),
    (
        re.compile(
            r"\b([A-Za-z0-9_.-]{2,48})\s+lives\s+in\s+([A-Za-z0-9_.:/-]{2,64})\b",
            re.I,
        ),
        "lives_in",
    ),
    (
        re.compile(
            r"\b([A-Za-z0-9_.-]{2,48})\s+deployed\s+to\s+([A-Za-z0-9_.:/-]{2,64})\b",
            re.I,
        ),
        "deployed_to",
    ),
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9_.:/-]+|[\u4e00-\u9fff]+")
_RRF_K = 60
_MAX_EMB_CACHE = 4096
_SQL_IN_CHUNK = 500


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _scope_filter_clause(col: str, value: str | None) -> tuple[str, tuple[Any, ...]]:
    clean = str(value or "").strip()
    if clean:
        return f"m.{col} = ?", (clean,)
    return f"(m.{col} IS NULL OR m.{col} = '')", ()

_KG_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create bi-temporal knowledge graph tables",
        sql_sqlite="""
            CREATE TABLE IF NOT EXISTS kg_memories (
                memory_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                org_id TEXT,
                scope_type TEXT NOT NULL DEFAULT 'workspace',
                scope_id TEXT NOT NULL DEFAULT 'default',
                user_id TEXT,
                agent_id TEXT,
                session_id TEXT,
                project_id TEXT,
                memory_type TEXT NOT NULL DEFAULT 'semantic',
                content TEXT NOT NULL,
                content_norm TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                tags_json TEXT NOT NULL DEFAULT '[]',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                citations_json TEXT NOT NULL DEFAULT '[]',
                embedding_json TEXT NOT NULL DEFAULT '[]',
                confidence REAL NOT NULL DEFAULT 1.0,
                importance REAL NOT NULL DEFAULT 0.5,
                access_count INTEGER NOT NULL DEFAULT 0,
                last_accessed_at REAL,
                valid_at REAL NOT NULL,
                invalid_at REAL,
                recorded_at REAL NOT NULL,
                expired_at REAL,
                superseded_by TEXT,
                taint_tier TEXT NOT NULL DEFAULT 'trusted_owner',
                deleted INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_kg_mem_ws_valid
                ON kg_memories(workspace_id, deleted, valid_at DESC);
            CREATE INDEX IF NOT EXISTS idx_kg_mem_scope
                ON kg_memories(workspace_id, user_id, agent_id, session_id, project_id);

            CREATE TABLE IF NOT EXISTS kg_entities (
                entity_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                canonical_name TEXT NOT NULL,
                display_name TEXT NOT NULL,
                entity_type TEXT NOT NULL DEFAULT 'concept',
                attributes_json TEXT NOT NULL DEFAULT '{}',
                first_seen_at REAL NOT NULL,
                last_seen_at REAL NOT NULL,
                UNIQUE(workspace_id, canonical_name, entity_type)
            );
            CREATE INDEX IF NOT EXISTS idx_kg_ent_ws_name
                ON kg_entities(workspace_id, canonical_name);

            CREATE TABLE IF NOT EXISTS kg_edges (
                edge_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                source_entity_id TEXT NOT NULL,
                relation TEXT NOT NULL,
                target_entity_id TEXT NOT NULL,
                fact_text TEXT NOT NULL DEFAULT '',
                memory_id TEXT NOT NULL,
                confidence REAL NOT NULL DEFAULT 1.0,
                valid_at REAL NOT NULL,
                invalid_at REAL,
                recorded_at REAL NOT NULL,
                expired_at REAL,
                superseded_by TEXT,
                attributes_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_kg_edges_ws_src
                ON kg_edges(workspace_id, source_entity_id, relation, valid_at DESC);
            CREATE INDEX IF NOT EXISTS idx_kg_edges_ws_tgt
                ON kg_edges(workspace_id, target_entity_id, valid_at DESC);
            CREATE INDEX IF NOT EXISTS idx_kg_edges_mem
                ON kg_edges(memory_id);

            CREATE TABLE IF NOT EXISTS kg_memory_entities (
                memory_id TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                PRIMARY KEY(memory_id, entity_id)
            );

            CREATE TABLE IF NOT EXISTS kg_history (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                memory_id TEXT,
                edge_id TEXT,
                action TEXT NOT NULL,
                actor TEXT,
                detail_json TEXT NOT NULL DEFAULT '{}',
                ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_kg_history_ws_mem
                ON kg_history(workspace_id, memory_id, ts DESC);
        """,
        sql_postgres="""
            CREATE TABLE IF NOT EXISTS kg_memories (
                memory_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                org_id TEXT,
                scope_type TEXT NOT NULL DEFAULT 'workspace',
                scope_id TEXT NOT NULL DEFAULT 'default',
                user_id TEXT,
                agent_id TEXT,
                session_id TEXT,
                project_id TEXT,
                memory_type TEXT NOT NULL DEFAULT 'semantic',
                content TEXT NOT NULL,
                content_norm TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                tags_json TEXT NOT NULL DEFAULT '[]',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                citations_json TEXT NOT NULL DEFAULT '[]',
                embedding_json TEXT NOT NULL DEFAULT '[]',
                confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0,
                importance DOUBLE PRECISION NOT NULL DEFAULT 0.5,
                access_count INTEGER NOT NULL DEFAULT 0,
                last_accessed_at DOUBLE PRECISION,
                valid_at DOUBLE PRECISION NOT NULL,
                invalid_at DOUBLE PRECISION,
                recorded_at DOUBLE PRECISION NOT NULL,
                expired_at DOUBLE PRECISION,
                superseded_by TEXT,
                taint_tier TEXT NOT NULL DEFAULT 'trusted_owner',
                deleted INTEGER NOT NULL DEFAULT 0,
                updated_at DOUBLE PRECISION NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_kg_mem_ws_valid
                ON kg_memories(workspace_id, deleted, valid_at DESC);
            CREATE INDEX IF NOT EXISTS idx_kg_mem_scope
                ON kg_memories(workspace_id, user_id, agent_id, session_id, project_id);

            CREATE TABLE IF NOT EXISTS kg_entities (
                entity_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                canonical_name TEXT NOT NULL,
                display_name TEXT NOT NULL,
                entity_type TEXT NOT NULL DEFAULT 'concept',
                attributes_json TEXT NOT NULL DEFAULT '{}',
                first_seen_at DOUBLE PRECISION NOT NULL,
                last_seen_at DOUBLE PRECISION NOT NULL,
                UNIQUE(workspace_id, canonical_name, entity_type)
            );
            CREATE INDEX IF NOT EXISTS idx_kg_ent_ws_name
                ON kg_entities(workspace_id, canonical_name);

            CREATE TABLE IF NOT EXISTS kg_edges (
                edge_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                source_entity_id TEXT NOT NULL,
                relation TEXT NOT NULL,
                target_entity_id TEXT NOT NULL,
                fact_text TEXT NOT NULL DEFAULT '',
                memory_id TEXT NOT NULL,
                confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0,
                valid_at DOUBLE PRECISION NOT NULL,
                invalid_at DOUBLE PRECISION,
                recorded_at DOUBLE PRECISION NOT NULL,
                expired_at DOUBLE PRECISION,
                superseded_by TEXT,
                attributes_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_kg_edges_ws_src
                ON kg_edges(workspace_id, source_entity_id, relation, valid_at DESC);
            CREATE INDEX IF NOT EXISTS idx_kg_edges_ws_tgt
                ON kg_edges(workspace_id, target_entity_id, valid_at DESC);
            CREATE INDEX IF NOT EXISTS idx_kg_edges_mem
                ON kg_edges(memory_id);

            CREATE TABLE IF NOT EXISTS kg_memory_entities (
                memory_id TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                PRIMARY KEY(memory_id, entity_id)
            );

            CREATE TABLE IF NOT EXISTS kg_history (
                event_id BIGSERIAL PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default',
                memory_id TEXT,
                edge_id TEXT,
                action TEXT NOT NULL,
                actor TEXT,
                detail_json TEXT NOT NULL DEFAULT '{}',
                ts DOUBLE PRECISION NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_kg_history_ws_mem
                ON kg_history(workspace_id, memory_id, ts DESC);
        """,
    ),
)


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def _canonical_entity_name(name: str) -> str:
    return re.sub(r"\s+", " ", str(name or "").strip().lower())


def _tokenize(text: str) -> list[str]:
    low = str(text or "").lower()
    raw = _TOKEN_RE.findall(low)
    tokens: list[str] = []
    for tok in raw:
        tokens.append(tok)
        if re.match(r"^[\u4e00-\u9fff]+$", tok) and len(tok) > 1:
            tokens.extend(tok[i : i + 2] for i in range(len(tok) - 1))
        elif len(tok) >= 5:
            tokens.extend(tok[i : i + 3] for i in range(min(len(tok) - 2, 12)))
    return tokens


def compute_text_embedding(text: str, dims: int = 64) -> list[float]:
    """Compute a deterministic L2-normalized dense hashed embedding vector."""
    vec = [0.0] * dims
    tokens = _tokenize(text)
    if not tokens:
        return vec
    features = list(tokens)
    for i in range(len(tokens) - 1):
        features.append(f"{tokens[i]}|{tokens[i + 1]}")
    for feat in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        val = int.from_bytes(digest, "little")
        idx = val % dims
        sign = 1.0 if ((val >> 8) & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0.0:
        vec = [round(v / norm, 6) for v in vec]
    return vec


def _cosine_sim(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(float(x) * float(y) for x, y in zip(a, b))
    na = math.sqrt(sum(float(x) * float(x) for x in a))
    nb = math.sqrt(sum(float(y) * float(y) for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (na * nb)))


def extract_triples(text: str) -> list[tuple[str, str, str, str]]:
    """Extract normalized `(subject, relation, object, fact_text)` triples from text."""
    triples: list[tuple[str, str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    _STOP = frozenset({"the", "a", "an", "this", "that", "it", "they", "we", "and", "or", "but", "not", "is", "are"})
    for pat, fixed_rel in _TRIPLE_PATTERNS:
        for match in pat.finditer(text or ""):
            if fixed_rel:
                subj, obj = match.group(1), match.group(2)
                rel = fixed_rel
            else:
                subj, rel, obj = match.group(1), match.group(2), match.group(3)
            rel_clean = rel.strip().lower()
            if subj.lower() in _STOP or obj.lower() in _STOP:
                continue
            key = (_canonical_entity_name(subj), rel_clean, _canonical_entity_name(obj))
            if key in seen:
                continue
            seen.add(key)
            triples.append((subj.strip(), rel_clean, obj.strip(), match.group(0).strip()))
    return triples


def _validate_finite_float(value: Any, name: str, *, allow_none: bool = False) -> float | None:
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"{name} must be a finite number")
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number, not bool")
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite")
    return out


def _detect_memory_poisoning(text: str) -> list[str]:
    raw = str(text or "")
    if not raw.strip():
        return []
    nfkc = unicodedata.normalize("NFKC", raw)
    stripped = _ZERO_WIDTH_RE.sub("", nfkc)
    variants: list[str] = [raw, stripped]
    collapsed = re.sub(r"\s+", " ", stripped)
    if collapsed != stripped:
        variants.append(collapsed)

    for match in list(_BASE64_TOKEN_RE.finditer(stripped))[:8]:
        tok = match.group(0)
        padded = tok + ("=" * ((4 - (len(tok) % 4)) % 4))
        for alt in (False, True):
            try:
                decoded_bytes = base64.urlsafe_b64decode(padded) if alt else base64.b64decode(padded, validate=True)
                decoded = decoded_bytes.decode("utf-8", errors="ignore")
            except Exception:
                continue
            if decoded and len(decoded.strip()) >= 8:
                variants.append(_ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", decoded)))
                break

    hits: list[str] = []
    seen: set[str] = set()
    for pat, desc in _POISON_PATTERNS:
        if any(pat.search(v) for v in variants):
            if desc not in seen:
                seen.add(desc)
                hits.append(desc)
    return hits


@dataclass(frozen=True)
class MemoryNode:
    memory_id: str
    workspace_id: str
    org_id: str | None
    scope_type: str
    scope_id: str
    user_id: str | None
    agent_id: str | None
    session_id: str | None
    project_id: str | None
    memory_type: str
    content: str
    summary: str
    tags: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    citations: tuple[dict[str, Any], ...] = ()
    confidence: float = 1.0
    importance: float = 0.5
    access_count: int = 0
    last_accessed_at: float | None = None
    valid_at: float = 0.0
    invalid_at: float | None = None
    recorded_at: float = 0.0
    expired_at: float | None = None
    superseded_by: str | None = None
    taint_tier: str = "trusted_owner"
    deleted: bool = False
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EntityNode:
    entity_id: str
    workspace_id: str
    canonical_name: str
    display_name: str
    entity_type: str = "concept"
    attributes: dict[str, Any] = field(default_factory=dict)
    first_seen_at: float = 0.0
    last_seen_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class GraphEdge:
    edge_id: str
    workspace_id: str
    source_entity_id: str
    relation: str
    target_entity_id: str
    fact_text: str
    memory_id: str
    confidence: float
    valid_at: float
    invalid_at: float | None
    recorded_at: float
    expired_at: float | None
    superseded_by: str | None
    attributes: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _bitemporal_match(
    *,
    item_valid_at: float,
    item_invalid_at: float | None,
    item_recorded_at: float,
    item_expired_at: float | None,
    valid_at: float | None,
    as_of_recorded_at: float | None,
    include_invalid: bool,
) -> bool:
    if as_of_recorded_at is not None:
        t_rec = float(as_of_recorded_at)
        if item_recorded_at > t_rec:
            return False
        if not include_invalid and item_expired_at is not None and item_expired_at <= t_rec:
            return False
    if valid_at is not None:
        t_val = float(valid_at)
        if item_valid_at > t_val:
            return False
        if not include_invalid and item_invalid_at is not None:
            # If transaction time didn't know about this invalidation yet, ignore future invalidation.
            if as_of_recorded_at is None or (item_expired_at is not None and item_expired_at <= float(as_of_recorded_at)):
                if item_invalid_at <= t_val:
                    return False
        return True
    if include_invalid:
        return True
    if as_of_recorded_at is not None:
        # Active at transaction time T_rec means it wasn't expired as of T_rec.
        return item_expired_at is None or item_expired_at > float(as_of_recorded_at)
    return item_invalid_at is None


class BiTemporalKnowledgeGraph:
    """Thread-safe Bi-Temporal Knowledge Graph + Memory-as-a-Service RelationalStore."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        resolved = db_path or (get_state_dir() / "memory" / "knowledge_graph.sqlite")
        self.db_path = resolved
        if store is not None:
            self._store = store
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            self._store = open_relational_store("memory_kg", resolved)
        self._store.apply_migrations("memory_kg", _KG_MIGRATIONS)
        self._emb_cache: OrderedDict[tuple[str, float], list[float]] = OrderedDict()

    def _decode_embedding(self, row: Any) -> list[float]:
        mid = str(row["memory_id"])
        updated_at = float(row["updated_at"] or 0.0)
        key = (mid, updated_at)
        cached = self._emb_cache.get(key)
        if cached is not None:
            self._emb_cache.move_to_end(key)
            return cached
        try:
            emb = [float(x) for x in json.loads(str(row["embedding_json"] or "[]"))]
        except (TypeError, ValueError):
            emb = []
        self._emb_cache[key] = emb
        self._emb_cache.move_to_end(key)
        while len(self._emb_cache) > _MAX_EMB_CACHE:
            self._emb_cache.popitem(last=False)
        return emb

    def _invalidate_emb_cache(self, memory_id: str) -> None:
        stale = [k for k in self._emb_cache if k[0] == memory_id]
        for k in stale:
            self._emb_cache.pop(k, None)

    def _insert_triples_and_entities_locked(
        self,
        *,
        workspace_id: str,
        memory_id: str,
        parsed_triples: Sequence[tuple[str, str, str, str]],
        clean_entities: Sequence[str],
        user_id: str | None,
        project_id: str | None,
        agent_id: str | None,
        session_id: str | None,
        confidence: float,
        eff_valid_at: float,
        eff_recorded_at: float,
        actor: str | None,
    ) -> None:
        linked_entity_ids: list[str] = []
        for s, rel, o, ft in parsed_triples:
            src_id = self._upsert_entity_locked(workspace_id=workspace_id, name=s, ts=eff_recorded_at)
            tgt_id = self._upsert_entity_locked(workspace_id=workspace_id, name=o, ts=eff_recorded_at)
            linked_entity_ids.extend((src_id, tgt_id))
            edge_id = f"edge_{uuid.uuid4().hex[:14]}"

            if rel in FUNCTIONAL_RELATIONS:
                scope_clauses: list[str] = []
                scope_params: list[Any] = []
                for col, val in (
                    ("user_id", user_id),
                    ("project_id", project_id),
                    ("agent_id", agent_id),
                    ("session_id", session_id),
                ):
                    clause, params = _scope_filter_clause(col, val)
                    scope_clauses.append(clause)
                    scope_params.extend(params)
                sql_conf = (
                    "SELECT e.* FROM kg_edges e "
                    "JOIN kg_memories m ON m.memory_id = e.memory_id "
                    "WHERE e.workspace_id = ? AND e.source_entity_id = ? AND e.relation = ? "
                    "  AND e.target_entity_id != ? AND e.invalid_at IS NULL "
                    f"  AND m.deleted = 0 AND {' AND '.join(scope_clauses)}"
                )
                params_conf: tuple[Any, ...] = (workspace_id, src_id, rel, tgt_id, *scope_params)
                conflicts = self._store.fetchall(sql_conf, params_conf)
                for conf_row in conflicts:
                    cid = str(conf_row["edge_id"])
                    self._store.execute(
                        """
                        UPDATE kg_edges
                        SET invalid_at = ?, expired_at = ?, superseded_by = ?
                        WHERE edge_id = ?
                        """,
                        (eff_valid_at, eff_recorded_at, edge_id, cid),
                    )
                    self._record_history_locked(
                        workspace_id=workspace_id,
                        memory_id=str(conf_row["memory_id"]),
                        edge_id=cid,
                        action="edge_superseded",
                        actor=actor,
                        detail={"superseded_by": edge_id, "new_object": o, "valid_at": eff_valid_at},
                        ts=eff_recorded_at,
                    )

            self._store.execute(
                """
                INSERT INTO kg_edges (
                    edge_id, workspace_id, source_entity_id, relation, target_entity_id,
                    fact_text, memory_id, confidence, valid_at, invalid_at,
                    recorded_at, expired_at, superseded_by, attributes_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, NULL, '{}')
                """,
                (edge_id, workspace_id, src_id, rel, tgt_id, ft, memory_id, confidence, eff_valid_at, eff_recorded_at),
            )

        for raw_ent in clean_entities:
            linked_entity_ids.append(
                self._upsert_entity_locked(workspace_id=workspace_id, name=raw_ent, ts=eff_recorded_at)
            )

        for eid in dict.fromkeys(linked_entity_ids):
            self._store.execute(
                "INSERT INTO kg_memory_entities (memory_id, entity_id) VALUES (?, ?) ON CONFLICT(memory_id, entity_id) DO NOTHING",
                (memory_id, eid),
            )

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _row_to_memory(row: Any) -> MemoryNode:
        try:
            tags = tuple(str(x) for x in json.loads(str(row["tags_json"] or "[]")))
        except (TypeError, ValueError):
            tags = ()
        try:
            meta = json.loads(str(row["metadata_json"] or "{}"))
        except (TypeError, ValueError):
            meta = {}
        try:
            cites = tuple(dict(x) for x in json.loads(str(row["citations_json"] or "[]")) if isinstance(x, dict))
        except (TypeError, ValueError):
            cites = ()
        return MemoryNode(
            memory_id=str(row["memory_id"]),
            workspace_id=str(row["workspace_id"] or "default"),
            org_id=str(row["org_id"]) if row["org_id"] else None,
            scope_type=str(row["scope_type"] or "workspace"),
            scope_id=str(row["scope_id"] or "default"),
            user_id=str(row["user_id"]) if row["user_id"] else None,
            agent_id=str(row["agent_id"]) if row["agent_id"] else None,
            session_id=str(row["session_id"]) if row["session_id"] else None,
            project_id=str(row["project_id"]) if row["project_id"] else None,
            memory_type=str(row["memory_type"] or "semantic"),
            content=str(row["content"]),
            summary=str(row["summary"] or ""),
            tags=tags,
            metadata=meta if isinstance(meta, dict) else {},
            citations=cites,
            confidence=float(row["confidence"] if row["confidence"] is not None else 1.0),
            importance=float(row["importance"] if row["importance"] is not None else 0.5),
            access_count=int(row["access_count"] or 0),
            last_accessed_at=float(row["last_accessed_at"]) if row["last_accessed_at"] is not None else None,
            valid_at=float(row["valid_at"]),
            invalid_at=float(row["invalid_at"]) if row["invalid_at"] is not None else None,
            recorded_at=float(row["recorded_at"]),
            expired_at=float(row["expired_at"]) if row["expired_at"] is not None else None,
            superseded_by=str(row["superseded_by"]) if row["superseded_by"] else None,
            taint_tier=str(row["taint_tier"] or "trusted_owner"),
            deleted=bool(row["deleted"]),
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _row_to_entity(row: Any) -> EntityNode:
        try:
            attrs = json.loads(str(row["attributes_json"] or "{}"))
        except (TypeError, ValueError):
            attrs = {}
        return EntityNode(
            entity_id=str(row["entity_id"]),
            workspace_id=str(row["workspace_id"] or "default"),
            canonical_name=str(row["canonical_name"]),
            display_name=str(row["display_name"]),
            entity_type=str(row["entity_type"] or "concept"),
            attributes=attrs if isinstance(attrs, dict) else {},
            first_seen_at=float(row["first_seen_at"]),
            last_seen_at=float(row["last_seen_at"]),
        )

    @staticmethod
    def _row_to_edge(row: Any) -> GraphEdge:
        try:
            attrs = json.loads(str(row["attributes_json"] or "{}"))
        except (TypeError, ValueError):
            attrs = {}
        return GraphEdge(
            edge_id=str(row["edge_id"]),
            workspace_id=str(row["workspace_id"] or "default"),
            source_entity_id=str(row["source_entity_id"]),
            relation=str(row["relation"]),
            target_entity_id=str(row["target_entity_id"]),
            fact_text=str(row["fact_text"] or ""),
            memory_id=str(row["memory_id"]),
            confidence=float(row["confidence"] if row["confidence"] is not None else 1.0),
            valid_at=float(row["valid_at"]),
            invalid_at=float(row["invalid_at"]) if row["invalid_at"] is not None else None,
            recorded_at=float(row["recorded_at"]),
            expired_at=float(row["expired_at"]) if row["expired_at"] is not None else None,
            superseded_by=str(row["superseded_by"]) if row["superseded_by"] else None,
            attributes=attrs if isinstance(attrs, dict) else {},
        )

    def _audit(
        self,
        *,
        action: str,
        outcome: str,
        workspace_id: str,
        resource: str,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        try:
            get_audit_chain_store().append(
                category="memory_kg",
                action=action,
                outcome=outcome,
                workspace_id=workspace_id,
                resource=resource,
                metadata=dict(detail or {}),
            )
        except Exception:
            _log.debug("memory_kg audit skipped", exc_info=True)

    def _apply_inline_dlp(self, text: str, *, workspace_id: str) -> str:
        """Apply workspace DLP or baseline secret redaction to a string field."""
        if not text:
            return text
        try:
            engine = get_dlp_engine()
            if engine.is_active(workspace_id=workspace_id):
                decision = engine.inspect_text(
                    text,
                    direction="memory_write",
                    tool_name="memory_kg",
                    workspace_id=workspace_id,
                    record_audit=True,
                )
                if decision.blocked:
                    raise PermissionError(f"dlp_blocked: {decision.reason or 'sensitive content rejected by DLP'}")
                if decision.matched:
                    return decision.sanitized_text
            elif contains_secret_material(text):
                from openprogram.state.secrets.removal import remove_secrets

                return remove_secrets(text, "[DLP REDACTED]")
        except PermissionError:
            raise
        except Exception:
            _log.debug("inline DLP check skipped during memory write", exc_info=True)
        return text

    def _screen_aux_text(
        self,
        raw: Any,
        *,
        workspace_id: str,
        field_name: str,
        max_chars: int = _MAX_SUMMARY_CHARS,
    ) -> str:
        """Validate poisoning patterns, size bound, and DLP on auxiliary string fields."""
        text = str(raw or "").strip()
        if not text:
            return ""
        if len(text) > max_chars:
            raise ValueError(f"{field_name} exceeds maximum length of {max_chars} chars")
        hits = _detect_memory_poisoning(text)
        if hits:
            self._audit(
                action="memory.poisoning_blocked",
                outcome="blocked",
                workspace_id=workspace_id,
                resource=field_name,
                detail={"hits": hits[:6], "field": field_name},
            )
            raise PermissionError(
                f"memory_poisoning_blocked: detected prompt-injection pattern in {field_name} ({hits[0]})"
            )
        return self._apply_inline_dlp(text, workspace_id=workspace_id)

    def _screen_metadata(
        self,
        raw: Any,
        *,
        workspace_id: str,
        depth: int = 0,
    ) -> Any:
        """Recursively screen metadata keys and string values against poisoning and DLP."""
        if depth > 4:
            return raw
        if isinstance(raw, Mapping):
            if len(raw) > _MAX_META_KEYS:
                raise ValueError(f"metadata exceeds maximum of {_MAX_META_KEYS} keys at depth {depth}")
            out: dict[str, Any] = {}
            for k, v in raw.items():
                key_str = self._screen_aux_text(
                    str(k),
                    workspace_id=workspace_id,
                    field_name="metadata_key",
                    max_chars=256,
                )
                out[key_str] = self._screen_metadata(v, workspace_id=workspace_id, depth=depth + 1)
            return out
        if isinstance(raw, (list, tuple)):
            return [self._screen_metadata(v, workspace_id=workspace_id, depth=depth + 1) for v in list(raw)[:64]]
        if isinstance(raw, str):
            return self._screen_aux_text(raw, workspace_id=workspace_id, field_name="metadata_value")
        if isinstance(raw, float) and not math.isfinite(raw):
            raise ValueError("metadata contains non-finite float")
        return raw

    def _screen_memory_content(
        self,
        content: str,
        *,
        workspace_id: str,
        session_id: str | None,
        allow_tainted_session: bool = False,
    ) -> tuple[str, str]:
        """Run memory-poisoning, session-taint, and DLP checks. Returns `(sanitized_content, taint_tier)`."""
        text = str(content or "").strip()
        if not text:
            raise ValueError("memory content must be non-empty")
        if len(text) > _MAX_CONTENT_CHARS:
            raise ValueError(f"memory content exceeds maximum length of {_MAX_CONTENT_CHARS} chars")

        hits = _detect_memory_poisoning(text)
        if hits:
            self._audit(
                action="memory.poisoning_blocked",
                outcome="blocked",
                workspace_id=workspace_id,
                resource=session_id or workspace_id,
                detail={"hits": hits[:6]},
            )
            raise PermissionError(f"memory_poisoning_blocked: detected prompt-injection pattern ({hits[0]})")

        taint_tier = "trusted_owner"
        if session_id and not allow_tainted_session:
            try:
                sess = get_taint_ledger().get_session(session_id)
                if sess is not None:
                    taint_tier = sess.tier
                    if sess.suspicious or TIER_RANK.get(sess.tier, 0) >= TIER_RANK["suspicious_injection"]:
                        self._audit(
                            action="memory.tainted_write_blocked",
                            outcome="blocked",
                            workspace_id=workspace_id,
                            resource=session_id,
                            detail={"tier": sess.tier},
                        )
                        raise PermissionError("memory_poisoning_blocked: session holds suspicious untrusted input")
            except PermissionError:
                raise
            except Exception:
                _log.debug("taint ledger lookup skipped during memory write", exc_info=True)

        text = self._apply_inline_dlp(text, workspace_id=workspace_id)
        return text, taint_tier

    def _upsert_entity_locked(
        self,
        *,
        workspace_id: str,
        name: str,
        entity_type: str = "concept",
        ts: float,
    ) -> str:
        canon = _canonical_entity_name(name)
        if not canon:
            raise ValueError("entity name must be non-empty")
        etype = str(entity_type or "concept").strip().lower() or "concept"
        candidate_eid = f"ent_{uuid.uuid4().hex[:14]}"
        self._store.execute(
            """
            INSERT INTO kg_entities (
                entity_id, workspace_id, canonical_name, display_name,
                entity_type, attributes_json, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, '{}', ?, ?)
            ON CONFLICT(workspace_id, canonical_name, entity_type) DO UPDATE SET
                last_seen_at = excluded.last_seen_at
            """,
            (candidate_eid, workspace_id, canon, name.strip(), etype, ts, ts),
        )
        row = self._store.fetchone(
            "SELECT entity_id FROM kg_entities WHERE workspace_id = ? AND canonical_name = ? AND entity_type = ?",
            (workspace_id, canon, etype),
        )
        assert row is not None
        return str(row["entity_id"])

    def _record_history_locked(
        self,
        *,
        workspace_id: str,
        memory_id: str | None,
        edge_id: str | None,
        action: str,
        actor: str | None,
        detail: Mapping[str, Any] | None,
        ts: float,
    ) -> None:
        self._store.execute(
            """
            INSERT INTO kg_history (workspace_id, memory_id, edge_id, action, actor, detail_json, ts)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (workspace_id, memory_id, edge_id, action, actor, json.dumps(dict(detail or {})), ts),
        )

    def add_memory(
        self,
        content: str,
        *,
        memory_id: str | None = None,
        workspace_id: str = "default",
        org_id: str | None = None,
        scope_type: str = "workspace",
        scope_id: str = "",
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        memory_type: str = "semantic",
        summary: str = "",
        tags: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
        citations: Sequence[Mapping[str, Any]] = (),
        embedding: Sequence[float] | None = None,
        confidence: float = 1.0,
        importance: float = 0.5,
        valid_at: float | None = None,
        recorded_at: float | None = None,
        supersedes_memory_id: str | None = None,
        triples: Sequence[tuple[str, str, str] | Mapping[str, Any]] | None = None,
        entities: Sequence[str] | None = None,
        actor: str | None = None,
        sync_mesh: bool = False,
        allow_tainted_session: bool = False,
    ) -> MemoryNode:
        """Persist a bi-temporal memory, extract/link graph triples, and resolve contradictions."""
        ws = str(workspace_id or "default").strip() or "default"
        mtype = str(memory_type or "semantic").strip().lower()
        if mtype not in VALID_MEMORY_TYPES:
            raise ValueError(f"unsupported memory_type: {memory_type!r}")
        stype = str(scope_type or "workspace").strip().lower()
        if stype not in VALID_SCOPES:
            raise ValueError(f"unsupported scope_type: {scope_type!r}")
        sid = str(scope_id or ws).strip() or ws

        clean_content, taint_tier = self._screen_memory_content(
            content,
            workspace_id=ws,
            session_id=session_id,
            allow_tainted_session=allow_tainted_session,
        )
        now = time.time()
        eff_valid_at = float(
            _validate_finite_float(valid_at, "valid_at") if valid_at is not None else now
        )
        eff_recorded_at = float(
            _validate_finite_float(recorded_at, "recorded_at") if recorded_at is not None else now
        )
        if memory_id is not None:
            mid = str(memory_id).strip()
            if not mid:
                raise ValueError("memory_id must be non-empty")
        else:
            mid = f"mem_{uuid.uuid4().hex[:14]}"

        if embedding is not None:
            raw_emb = list(embedding)
            if len(raw_emb) > _MAX_EMBEDDING_DIMS:
                raise ValueError(f"embedding exceeds max dims {_MAX_EMBEDDING_DIMS}")
            emb = [float(_validate_finite_float(x, "embedding")) for x in raw_emb]
        else:
            emb = compute_text_embedding(clean_content)

        clean_summary = self._screen_aux_text(
            summary,
            workspace_id=ws,
            field_name="summary",
            max_chars=_MAX_SUMMARY_CHARS,
        )
        clean_tags: list[str] = []
        for raw_t in tags:
            t_val = self._screen_aux_text(raw_t, workspace_id=ws, field_name="tag", max_chars=256)
            if t_val and t_val not in clean_tags:
                clean_tags.append(t_val)
            if len(clean_tags) >= 32:
                break
        clean_meta = self._screen_metadata(dict(metadata or {}), workspace_id=ws)
        clean_cites = self._screen_metadata([dict(c) for c in citations if isinstance(c, Mapping)][:32], workspace_id=ws)
        conf = max(0.0, min(1.0, float(_validate_finite_float(confidence, "confidence"))))
        imp = max(0.0, min(1.0, float(_validate_finite_float(importance, "importance"))))

        parsed_triples: list[tuple[str, str, str, str]] = []
        if triples:
            for item in triples:
                if len(parsed_triples) >= _MAX_TRIPLES:
                    raise ValueError(f"triples exceeds maximum of {_MAX_TRIPLES}")
                if isinstance(item, Mapping):
                    s = self._screen_aux_text(item.get("subject"), workspace_id=ws, field_name="triple.subject", max_chars=256)
                    r = self._screen_aux_text(item.get("relation"), workspace_id=ws, field_name="triple.relation", max_chars=128).lower()
                    o = self._screen_aux_text(item.get("object"), workspace_id=ws, field_name="triple.object", max_chars=256)
                    ft = self._screen_aux_text(
                        item.get("fact_text") or (f"{s} {r} {o}" if s and r and o else ""),
                        workspace_id=ws,
                        field_name="triple.fact_text",
                        max_chars=1024,
                    )
                    if s and r and o:
                        parsed_triples.append((s, r, o, ft))
                elif isinstance(item, (tuple, list)) and len(item) >= 3:
                    s = self._screen_aux_text(item[0], workspace_id=ws, field_name="triple.subject", max_chars=256)
                    r = self._screen_aux_text(item[1], workspace_id=ws, field_name="triple.relation", max_chars=128).lower()
                    o = self._screen_aux_text(item[2], workspace_id=ws, field_name="triple.object", max_chars=256)
                    ft = self._screen_aux_text(
                        item[3] if len(item) >= 4 else (f"{s} {r} {o}" if s and r and o else ""),
                        workspace_id=ws,
                        field_name="triple.fact_text",
                        max_chars=1024,
                    )
                    if s and r and o:
                        parsed_triples.append((s, r, o, ft))
        for auto_t in extract_triples(clean_content):
            if len(parsed_triples) >= _MAX_TRIPLES:
                break
            if auto_t[:3] not in {(x[0], x[1], x[2]) for x in parsed_triples}:
                parsed_triples.append(auto_t)

        clean_entities: list[str] = []
        if entities is not None:
            for raw_ent in entities:
                if len(clean_entities) >= _MAX_ENTITIES:
                    raise ValueError(f"entities exceeds maximum of {_MAX_ENTITIES}")
                ent_name = self._screen_aux_text(raw_ent, workspace_id=ws, field_name="entity", max_chars=256)
                if ent_name:
                    clean_entities.append(ent_name)

        with self._lock, self._store.transaction():
            existing_owner = self._store.fetchone(
                "SELECT workspace_id FROM kg_memories WHERE memory_id = ?",
                (mid,),
            )
            if existing_owner is not None and str(existing_owner["workspace_id"] or "") != ws:
                raise PermissionError("cross_workspace_memory_conflict")

            self._store.execute(
                """
                INSERT INTO kg_memories (
                    memory_id, workspace_id, org_id, scope_type, scope_id,
                    user_id, agent_id, session_id, project_id, memory_type,
                    content, content_norm, summary, tags_json, metadata_json,
                    citations_json, embedding_json, confidence, importance,
                    access_count, last_accessed_at, valid_at, invalid_at,
                    recorded_at, expired_at, superseded_by, taint_tier, deleted, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, NULL, ?, NULL, NULL, ?, 0, ?)
                ON CONFLICT(memory_id) DO UPDATE SET
                    content = excluded.content,
                    content_norm = excluded.content_norm,
                    summary = excluded.summary,
                    tags_json = excluded.tags_json,
                    metadata_json = excluded.metadata_json,
                    citations_json = excluded.citations_json,
                    embedding_json = excluded.embedding_json,
                    confidence = excluded.confidence,
                    importance = excluded.importance,
                    updated_at = excluded.updated_at
                """,
                (
                    mid, ws, org_id, stype, sid,
                    user_id, agent_id, session_id, project_id, mtype,
                    clean_content, _norm_text(clean_content), clean_summary,
                    json.dumps(clean_tags, allow_nan=False),
                    json.dumps(clean_meta, allow_nan=False),
                    json.dumps(clean_cites, allow_nan=False),
                    json.dumps(emb, allow_nan=False),
                    conf, imp, eff_valid_at, eff_recorded_at, taint_tier, now,
                ),
            )

            # On upsert of an existing memory_id, clear prior edges and entity links
            # before inserting the new ones so stale facts do not linger.
            if existing_owner is not None:
                self._invalidate_emb_cache(mid)
                self._store.execute(
                    "DELETE FROM kg_edges WHERE memory_id = ? AND workspace_id = ?",
                    (mid, ws),
                )
                self._store.execute(
                    "DELETE FROM kg_memory_entities WHERE memory_id = ?",
                    (mid,),
                )

            # Handle explicit memory supersession
            if supersedes_memory_id:
                self._store.execute(
                    """
                    UPDATE kg_memories
                    SET invalid_at = COALESCE(invalid_at, ?),
                        expired_at = COALESCE(expired_at, ?),
                        superseded_by = COALESCE(superseded_by, ?),
                        updated_at = ?
                    WHERE memory_id = ? AND workspace_id = ?
                    """,
                    (eff_valid_at, eff_recorded_at, mid, now, supersedes_memory_id, ws),
                )
                self._store.execute(
                    """
                    UPDATE kg_edges
                    SET invalid_at = COALESCE(invalid_at, ?),
                        expired_at = COALESCE(expired_at, ?),
                        superseded_by = COALESCE(superseded_by, ?)
                    WHERE memory_id = ? AND workspace_id = ?
                    """,
                    (eff_valid_at, eff_recorded_at, mid, supersedes_memory_id, ws),
                )
                self._invalidate_emb_cache(supersedes_memory_id)
                self._record_history_locked(
                    workspace_id=ws,
                    memory_id=supersedes_memory_id,
                    edge_id=None,
                    action="superseded",
                    actor=actor,
                    detail={"superseded_by": mid, "valid_at": eff_valid_at},
                    ts=eff_recorded_at,
                )

            # Upsert entities & bi-temporal edges, invalidating conflicting functional facts.
            self._insert_triples_and_entities_locked(
                workspace_id=ws,
                memory_id=mid,
                parsed_triples=parsed_triples,
                clean_entities=clean_entities,
                user_id=user_id,
                project_id=project_id,
                agent_id=agent_id,
                session_id=session_id,
                confidence=conf,
                eff_valid_at=eff_valid_at,
                eff_recorded_at=eff_recorded_at,
                actor=actor,
            )

            self._record_history_locked(
                workspace_id=ws,
                memory_id=mid,
                edge_id=None,
                action="created",
                actor=actor,
                detail={"triples": len(parsed_triples), "tags": clean_tags},
                ts=eff_recorded_at,
            )

            row = self._store.fetchone("SELECT * FROM kg_memories WHERE memory_id = ?", (mid,))
            assert row is not None
            mem = self._row_to_memory(row)

        if sync_mesh:
            try:
                self._push_memory_to_mesh(mem)
            except Exception:
                _log.debug("failed pushing memory %s to mesh CRDT", mid, exc_info=True)
        _notify_kg_mutation(ws, "add_memory")
        return mem

    def _mesh_sync_active(self) -> bool:
        try:
            if configured_relational_dialect() == "postgres":
                return True
        except Exception:
            _log.debug("relational dialect lookup failed", exc_info=True)
        try:
            return (get_state_dir() / "agents" / "mesh_federation.db").exists()
        except Exception:
            return False

    def _emit_mesh_tombstone(self, workspace_id: str, memory_id: str, *, ts: float | None = None) -> None:
        if not self._mesh_sync_active():
            return
        try:
            from openprogram.state.mesh_state import get_mesh_state_store

            now = ts if ts is not None else time.time()
            get_mesh_state_store().put_crdt(
                "memory_kg",
                f"{workspace_id}:{memory_id}",
                {
                    "memory": {
                        "memory_id": memory_id,
                        "workspace_id": workspace_id,
                        "deleted": True,
                        "updated_at": now,
                    }
                },
                deleted=True,
            )
        except Exception:
            _log.debug("failed emitting mesh tombstone for %s", memory_id, exc_info=True)

    def _push_memory_to_mesh(self, mem: MemoryNode, *, mesh_store: Any = None) -> None:
        from openprogram.state.mesh_state import get_mesh_state_store

        ms = mesh_store or get_mesh_state_store()
        with self._lock:
            edge_rows = self._store.fetchall("SELECT * FROM kg_edges WHERE memory_id = ?", (mem.memory_id,))
            ent_rows = self._store.fetchall(
                """
                SELECT e.* FROM kg_entities e
                JOIN kg_memory_entities me ON me.entity_id = e.entity_id
                WHERE me.memory_id = ?
                """,
                (mem.memory_id,),
            )
        payload = {
            "memory": mem.to_dict(),
            "entities": [self._row_to_entity(e).to_dict() for e in ent_rows],
            "edges": [self._row_to_edge(e).to_dict() for e in edge_rows],
        }
        ms.put_crdt("memory_kg", f"{mem.workspace_id}:{mem.memory_id}", payload, deleted=mem.deleted)

    def get_memory(self, memory_id: str, *, workspace_id: str | None = None) -> dict[str, Any] | None:
        mid = str(memory_id or "").strip()
        if not mid:
            return None
        ws_filter = str(workspace_id or "").strip() or None
        with self._lock:
            if ws_filter is not None:
                row = self._store.fetchone(
                    "SELECT * FROM kg_memories WHERE memory_id = ? AND workspace_id = ?",
                    (mid, ws_filter),
                )
            else:
                row = self._store.fetchone("SELECT * FROM kg_memories WHERE memory_id = ?", (mid,))
            if row is None:
                return None
            mem = self._row_to_memory(row)
            ent_rows = self._store.fetchall(
                """
                SELECT e.* FROM kg_entities e
                JOIN kg_memory_entities me ON me.entity_id = e.entity_id
                WHERE me.memory_id = ?
                """,
                (mid,),
            )
            edge_rows = self._store.fetchall("SELECT * FROM kg_edges WHERE memory_id = ?", (mid,))
            hist_rows = self._store.fetchall(
                "SELECT * FROM kg_history WHERE memory_id = ? ORDER BY ts ASC, event_id ASC",
                (mid,),
            )
        return {
            "memory": mem.to_dict(),
            "entities": [self._row_to_entity(r).to_dict() for r in ent_rows],
            "edges": [self._row_to_edge(r).to_dict() for r in edge_rows],
            "history": [
                {
                    "event_id": int(h["event_id"]),
                    "action": str(h["action"]),
                    "actor": h["actor"],
                    "detail": json.loads(str(h["detail_json"] or "{}")),
                    "ts": float(h["ts"]),
                }
                for h in hist_rows
            ],
        }

    def list_memories(
        self,
        *,
        workspace_id: str = "default",
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        memory_type: str | None = None,
        include_invalid: bool = False,
        limit: int = 100,
    ) -> list[MemoryNode]:
        ws = str(workspace_id or "default").strip() or "default"
        cap = max(1, min(int(limit), 500))
        clauses = ["workspace_id = ?", "deleted = 0"]
        params: list[Any] = [ws]
        if not include_invalid:
            clauses.append("invalid_at IS NULL")
        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        if agent_id:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if memory_type:
            clauses.append("memory_type = ?")
            params.append(memory_type)
        params.append(cap)
        sql = f"SELECT * FROM kg_memories WHERE {' AND '.join(clauses)} ORDER BY valid_at DESC, recorded_at DESC LIMIT ?"
        with self._lock:
            rows = self._store.fetchall(sql, tuple(params))
        return [self._row_to_memory(r) for r in rows]

    def update_memory(
        self,
        memory_id: str,
        *,
        workspace_id: str | None = None,
        content: str | None = None,
        summary: str | None = None,
        tags: Sequence[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        importance: float | None = None,
        confidence: float | None = None,
        valid_at: float | None = None,
        invalid_at: float | None = None,
        actor: str | None = None,
    ) -> MemoryNode:
        mid = str(memory_id or "").strip()
        if not mid:
            raise KeyError(memory_id)
        ws_filter = str(workspace_id or "").strip() or None
        with self._lock, self._store.transaction():
            if ws_filter is not None:
                row = self._store.fetchone(
                    "SELECT * FROM kg_memories WHERE memory_id = ? AND workspace_id = ? AND deleted = 0",
                    (mid, ws_filter),
                )
            else:
                row = self._store.fetchone("SELECT * FROM kg_memories WHERE memory_id = ? AND deleted = 0", (mid,))
            if row is None:
                raise KeyError(f"unknown memory: {memory_id}")
            cur = self._row_to_memory(row)
            now = time.time()
            new_content = cur.content
            new_norm = _norm_text(cur.content)
            new_emb_json = str(row["embedding_json"])
            if content is not None:
                sanitized, _ = self._screen_memory_content(
                    content,
                    workspace_id=cur.workspace_id,
                    session_id=cur.session_id,
                )
                new_content = sanitized
                new_norm = _norm_text(sanitized)
                new_emb_json = json.dumps(compute_text_embedding(sanitized), allow_nan=False)
            if summary is not None:
                new_summary = self._screen_aux_text(
                    summary,
                    workspace_id=cur.workspace_id,
                    field_name="summary",
                    max_chars=_MAX_SUMMARY_CHARS,
                )
            else:
                new_summary = cur.summary
            if tags is not None:
                new_tags: list[str] = []
                for raw_t in tags:
                    t_val = self._screen_aux_text(raw_t, workspace_id=cur.workspace_id, field_name="tag", max_chars=256)
                    if t_val and t_val not in new_tags:
                        new_tags.append(t_val)
                    if len(new_tags) >= 32:
                        break
            else:
                new_tags = list(cur.tags)
            new_meta = (
                self._screen_metadata(dict(metadata), workspace_id=cur.workspace_id)
                if metadata is not None
                else dict(cur.metadata)
            )
            new_imp = (
                max(0.0, min(1.0, float(_validate_finite_float(importance, "importance"))))
                if importance is not None
                else cur.importance
            )
            new_conf = (
                max(0.0, min(1.0, float(_validate_finite_float(confidence, "confidence"))))
                if confidence is not None
                else cur.confidence
            )
            new_val = float(_validate_finite_float(valid_at, "valid_at")) if valid_at is not None else cur.valid_at
            new_inval = (
                float(_validate_finite_float(invalid_at, "invalid_at"))
                if invalid_at is not None
                else cur.invalid_at
            )
            new_exp = now if invalid_at is not None and cur.expired_at is None else cur.expired_at

            self._store.execute(
                """
                UPDATE kg_memories
                SET content = ?, content_norm = ?, summary = ?, tags_json = ?,
                    metadata_json = ?, embedding_json = ?, importance = ?, confidence = ?,
                    valid_at = ?, invalid_at = ?, expired_at = ?, updated_at = ?
                WHERE memory_id = ? AND workspace_id = ?
                """,
                (
                    new_content, new_norm, new_summary, json.dumps(new_tags, allow_nan=False),
                    json.dumps(new_meta, allow_nan=False), new_emb_json, new_imp, new_conf,
                    new_val, new_inval, new_exp, now, mid, cur.workspace_id,
                ),
            )
            content_changed = content is not None and new_content != cur.content
            if content_changed:
                self._invalidate_emb_cache(mid)
                self._store.execute(
                    """
                    UPDATE kg_edges
                    SET invalid_at = COALESCE(invalid_at, ?),
                        expired_at = COALESCE(expired_at, ?)
                    WHERE memory_id = ? AND workspace_id = ? AND invalid_at IS NULL
                    """,
                    (now, now, mid, cur.workspace_id),
                )
                self._store.execute(
                    "DELETE FROM kg_memory_entities WHERE memory_id = ?",
                    (mid,),
                )
                if new_inval is None:
                    self._insert_triples_and_entities_locked(
                        workspace_id=cur.workspace_id,
                        memory_id=mid,
                        parsed_triples=extract_triples(new_content),
                        clean_entities=(),
                        user_id=cur.user_id,
                        project_id=cur.project_id,
                        agent_id=cur.agent_id,
                        session_id=cur.session_id,
                        confidence=new_conf,
                        eff_valid_at=new_val,
                        eff_recorded_at=now,
                        actor=actor,
                    )
            elif invalid_at is not None:
                self._invalidate_emb_cache(mid)
                self._store.execute(
                    """
                    UPDATE kg_edges
                    SET invalid_at = COALESCE(invalid_at, ?),
                        expired_at = COALESCE(expired_at, ?)
                    WHERE memory_id = ? AND workspace_id = ?
                    """,
                    (new_inval, new_exp or now, mid, cur.workspace_id),
                )
            self._record_history_locked(
                workspace_id=cur.workspace_id,
                memory_id=mid,
                edge_id=None,
                action="updated",
                actor=actor,
                detail={"invalidated": invalid_at is not None},
                ts=now,
            )
            fresh = self._store.fetchone("SELECT * FROM kg_memories WHERE memory_id = ?", (mid,))
            assert fresh is not None
            updated_mem = self._row_to_memory(fresh)
        _notify_kg_mutation(cur.workspace_id, "update_memory")
        return updated_mem

    def delete_memory(
        self,
        memory_id: str,
        *,
        workspace_id: str | None = None,
        hard: bool = False,
        actor: str | None = None,
    ) -> bool:
        mid = str(memory_id or "").strip()
        if not mid:
            return False
        ws_filter = str(workspace_id or "").strip() or None
        now = time.time()
        deleted_ws: str | None = None
        with self._lock, self._store.transaction():
            if ws_filter is not None:
                row = self._store.fetchone(
                    "SELECT * FROM kg_memories WHERE memory_id = ? AND workspace_id = ?",
                    (mid, ws_filter),
                )
            else:
                row = self._store.fetchone("SELECT * FROM kg_memories WHERE memory_id = ?", (mid,))
            if row is None:
                return False
            ws = str(row["workspace_id"] or "default")
            deleted_ws = ws
            self._invalidate_emb_cache(mid)
            if hard:
                self._store.execute("DELETE FROM kg_edges WHERE memory_id = ?", (mid,))
                self._store.execute("DELETE FROM kg_memory_entities WHERE memory_id = ?", (mid,))
                self._store.execute("DELETE FROM kg_history WHERE memory_id = ?", (mid,))
                self._store.execute("DELETE FROM kg_memories WHERE memory_id = ? AND workspace_id = ?", (mid, ws))
            else:
                self._store.execute(
                    """
                    UPDATE kg_memories
                    SET deleted = 1, invalid_at = COALESCE(invalid_at, ?),
                        expired_at = COALESCE(expired_at, ?), updated_at = ?
                    WHERE memory_id = ? AND workspace_id = ?
                    """,
                    (now, now, now, mid, ws),
                )
                self._store.execute(
                    """
                    UPDATE kg_edges
                    SET invalid_at = COALESCE(invalid_at, ?), expired_at = COALESCE(expired_at, ?)
                    WHERE memory_id = ? AND workspace_id = ?
                    """,
                    (now, now, mid, ws),
                )
                self._record_history_locked(
                    workspace_id=ws,
                    memory_id=mid,
                    edge_id=None,
                    action="deleted",
                    actor=actor,
                    detail={"hard": False},
                    ts=now,
                )
        if deleted_ws is not None:
            self._emit_mesh_tombstone(deleted_ws, mid, ts=now)
            _notify_kg_mutation(deleted_ws, "delete_memory")
        return True

    def query_graph(
        self,
        *,
        workspace_id: str = "default",
        entity: str | None = None,
        relation: str | None = None,
        valid_at: float | None = None,
        as_of_recorded_at: float | None = None,
        hops: int = 2,
        include_invalid: bool = False,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Query the bi-temporal knowledge graph at optional `(valid_at, as_of_recorded_at)` coordinates."""
        ws = str(workspace_id or "default").strip() or "default"
        max_hops = max(1, min(int(hops), 3))
        cap = max(1, min(int(limit), 500))
        rel_filter = str(relation or "").strip().lower() or None

        ent_by_id: dict[str, EntityNode] = {}
        out_edges: list[GraphEdge] = []
        out_ent_ids: set[str] = set()

        def _edge_matches(er: Any) -> GraphEdge | None:
            edge = self._row_to_edge(er)
            if not _bitemporal_match(
                item_valid_at=edge.valid_at,
                item_invalid_at=edge.invalid_at,
                item_recorded_at=edge.recorded_at,
                item_expired_at=edge.expired_at,
                valid_at=valid_at,
                as_of_recorded_at=as_of_recorded_at,
                include_invalid=include_invalid,
            ):
                return None
            if rel_filter and edge.relation.lower() != rel_filter:
                return None
            return edge

        def _load_entities_locked(eids: Sequence[str]) -> None:
            missing = [eid for eid in dict.fromkeys(eids) if eid not in ent_by_id]
            for start in range(0, len(missing), _SQL_IN_CHUNK):
                chunk = missing[start:start + _SQL_IN_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                for r in self._store.fetchall(
                    f"SELECT * FROM kg_entities WHERE workspace_id = ? AND entity_id IN ({placeholders})",
                    (ws, *chunk),
                ):
                    en = self._row_to_entity(r)
                    ent_by_id[en.entity_id] = en

        edge_filters = ["workspace_id = ?"]
        edge_base_params: list[Any] = [ws]
        if not include_invalid and valid_at is None and as_of_recorded_at is None:
            edge_filters.append("invalid_at IS NULL")
        if rel_filter:
            edge_filters.append("LOWER(relation) = ?")
            edge_base_params.append(rel_filter)
        edge_where = " AND ".join(edge_filters)

        with self._lock:
            if entity and str(entity).strip():
                target_canon = _canonical_entity_name(entity)
                like_pat = f"%{_escape_like(target_canon)}%"
                seed_rows = self._store.fetchall(
                    "SELECT * FROM kg_entities WHERE workspace_id = ? AND canonical_name LIKE ? ESCAPE '\\'",
                    (ws, like_pat),
                )
                seed_ids: list[str] = []
                for r in seed_rows:
                    en = self._row_to_entity(r)
                    ent_by_id[en.entity_id] = en
                    seed_ids.append(en.entity_id)

                visited_entities = set(seed_ids)
                frontier = list(seed_ids)
                kept_edges: list[GraphEdge] = []
                kept_edge_ids: set[str] = set()
                for _depth in range(max_hops):
                    if not frontier:
                        break
                    next_frontier: list[str] = []
                    for start in range(0, len(frontier), _SQL_IN_CHUNK):
                        chunk = frontier[start:start + _SQL_IN_CHUNK]
                        placeholders = ",".join("?" for _ in chunk)
                        rows = self._store.fetchall(
                            f"SELECT * FROM kg_edges WHERE {edge_where} "
                            f"AND (source_entity_id IN ({placeholders}) OR target_entity_id IN ({placeholders})) "
                            "ORDER BY valid_at DESC, recorded_at DESC",
                            (*edge_base_params, *chunk, *chunk),
                        )
                        for er in rows:
                            edge = _edge_matches(er)
                            if edge is None:
                                continue
                            if edge.edge_id not in kept_edge_ids:
                                kept_edge_ids.add(edge.edge_id)
                                kept_edges.append(edge)
                            for eid in (edge.source_entity_id, edge.target_entity_id):
                                if eid not in visited_entities:
                                    visited_entities.add(eid)
                                    next_frontier.append(eid)
                    frontier = next_frontier
                kept_edges.sort(key=lambda e: (-e.valid_at, -e.recorded_at))
                out_edges = kept_edges[:cap]
                out_ent_ids = (
                    visited_entities
                    | {e.source_entity_id for e in out_edges}
                    | {e.target_entity_id for e in out_edges}
                )
            else:
                if valid_at is None and as_of_recorded_at is None:
                    edge_rows = self._store.fetchall(
                        f"SELECT * FROM kg_edges WHERE {edge_where} ORDER BY valid_at DESC, recorded_at DESC LIMIT ?",
                        (*edge_base_params, cap),
                    )
                else:
                    edge_rows = self._store.fetchall(
                        f"SELECT * FROM kg_edges WHERE {edge_where} ORDER BY valid_at DESC, recorded_at DESC",
                        tuple(edge_base_params),
                    )
                for er in edge_rows:
                    edge = _edge_matches(er)
                    if edge is None:
                        continue
                    out_edges.append(edge)
                    if len(out_edges) >= cap:
                        break
                out_ent_ids = (
                    {e.source_entity_id for e in out_edges}
                    | {e.target_entity_id for e in out_edges}
                )

            _load_entities_locked(sorted(out_ent_ids))

        out_entities = [ent_by_id[eid].to_dict() for eid in sorted(out_ent_ids) if eid in ent_by_id]
        formatted_edges = []
        for e in out_edges:
            d = e.to_dict()
            d["source_name"] = ent_by_id[e.source_entity_id].display_name if e.source_entity_id in ent_by_id else e.source_entity_id
            d["target_name"] = ent_by_id[e.target_entity_id].display_name if e.target_entity_id in ent_by_id else e.target_entity_id
            formatted_edges.append(d)
        return {
            "workspace_id": ws,
            "valid_at": valid_at,
            "as_of_recorded_at": as_of_recorded_at,
            "entities": out_entities,
            "edges": formatted_edges,
        }

    def hybrid_search(
        self,
        query: str,
        *,
        workspace_id: str = "default",
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        memory_type: str | None = None,
        tags: Sequence[str] | None = None,
        valid_at: float | None = None,
        as_of_recorded_at: float | None = None,
        include_invalid: bool = False,
        exclude_user_scoped: bool = False,
        top_k: int = 10,
        graph_hops: int = 2,
    ) -> list[dict[str, Any]]:
        """4-way RRF hybrid search combining lexical, vector, graph-expansion, and temporal/importance signals."""
        ws = str(workspace_id or "default").strip() or "default"
        q_text = str(query or "").strip()
        q_tokens = set(_tokenize(q_text))
        q_emb = compute_text_embedding(q_text)
        k_lim = max(1, min(int(top_k), 100))
        req_tags = {str(t).strip().lower() for t in (tags or ()) if str(t).strip()}

        mem_clauses = ["workspace_id = ?", "deleted = 0"]
        mem_params: list[Any] = [ws]
        if not include_invalid:
            mem_clauses.append("invalid_at IS NULL")
        if user_id:
            mem_clauses.append("user_id = ?")
            mem_params.append(user_id)
        elif exclude_user_scoped:
            mem_clauses.append("(user_id IS NULL OR user_id = '')")
            mem_clauses.append("scope_type != 'user'")
        if agent_id:
            mem_clauses.append("agent_id = ?")
            mem_params.append(agent_id)
        if session_id:
            mem_clauses.append("session_id = ?")
            mem_params.append(session_id)
        if project_id:
            mem_clauses.append("project_id = ?")
            mem_params.append(project_id)
        if memory_type:
            mem_clauses.append("memory_type = ?")
            mem_params.append(memory_type)

        with self._lock:
            rows = self._store.fetchall(
                f"SELECT * FROM kg_memories WHERE {' AND '.join(mem_clauses)} ORDER BY valid_at DESC, recorded_at DESC LIMIT 2000",
                tuple(mem_params),
            )
            candidates: dict[str, tuple[MemoryNode, list[float]]] = {}
            for r in rows:
                mem = self._row_to_memory(r)
                if not _bitemporal_match(
                    item_valid_at=mem.valid_at,
                    item_invalid_at=mem.invalid_at,
                    item_recorded_at=mem.recorded_at,
                    item_expired_at=mem.expired_at,
                    valid_at=valid_at,
                    as_of_recorded_at=as_of_recorded_at,
                    include_invalid=include_invalid,
                ):
                    continue
                if user_id and mem.user_id != user_id:
                    continue
                if not user_id and exclude_user_scoped and (mem.user_id or mem.scope_type == "user"):
                    continue
                if agent_id and mem.agent_id != agent_id:
                    continue
                if session_id and mem.session_id != session_id:
                    continue
                if project_id and mem.project_id != project_id:
                    continue
                if memory_type and mem.memory_type != memory_type:
                    continue
                if req_tags and not req_tags.issubset({t.lower() for t in mem.tags}):
                    continue
                candidates[mem.memory_id] = (mem, self._decode_embedding(r))

            if not candidates:
                return []

            cand_ids = list(candidates.keys())
            ent_rows: list[Any] = []
            edge_rows: list[Any] = []
            link_rows: list[Any] = []
            for start in range(0, len(cand_ids), _SQL_IN_CHUNK):
                chunk = cand_ids[start:start + _SQL_IN_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                edge_rows.extend(
                    self._store.fetchall(
                        f"SELECT * FROM kg_edges WHERE workspace_id = ? AND memory_id IN ({placeholders})",
                        (ws, *chunk),
                    )
                )
                link_rows.extend(
                    self._store.fetchall(
                        f"SELECT memory_id, entity_id FROM kg_memory_entities WHERE memory_id IN ({placeholders})",
                        tuple(chunk),
                    )
                )
            linked_eids = list(dict.fromkeys(str(lr["entity_id"]) for lr in link_rows))
            for start in range(0, len(linked_eids), _SQL_IN_CHUNK):
                chunk = linked_eids[start:start + _SQL_IN_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                ent_rows.extend(
                    self._store.fetchall(
                        f"SELECT * FROM kg_entities WHERE workspace_id = ? AND entity_id IN ({placeholders})",
                        (ws, *chunk),
                    )
                )

        # Graph BFS expansion from query-matched entities
        q_low = q_text.lower()
        ent_by_id = {str(e["entity_id"]): self._row_to_entity(e) for e in ent_rows}
        seed_entities = {
            eid
            for eid, en in ent_by_id.items()
            if en.canonical_name in q_low or any(tok in en.canonical_name for tok in q_tokens if len(tok) >= 3)
        }
        mem_to_ents: dict[str, set[str]] = {}
        for lr in link_rows:
            mem_to_ents.setdefault(str(lr["memory_id"]), set()).add(str(lr["entity_id"]))

        active_edges: list[GraphEdge] = []
        for er in edge_rows:
            edge = self._row_to_edge(er)
            if edge.memory_id not in candidates:
                continue
            if _bitemporal_match(
                item_valid_at=edge.valid_at,
                item_invalid_at=edge.invalid_at,
                item_recorded_at=edge.recorded_at,
                item_expired_at=edge.expired_at,
                valid_at=valid_at,
                as_of_recorded_at=as_of_recorded_at,
                include_invalid=include_invalid,
            ):
                active_edges.append(edge)

        edge_adj: dict[str, list[GraphEdge]] = {}
        for edge in active_edges:
            edge_adj.setdefault(edge.source_entity_id, []).append(edge)
            if edge.target_entity_id != edge.source_entity_id:
                edge_adj.setdefault(edge.target_entity_id, []).append(edge)

        entity_hop_dist: dict[str, int] = {eid: 0 for eid in seed_entities}
        bfs: deque[tuple[str, int]] = deque((eid, 0) for eid in seed_entities)
        mem_edges_map: dict[str, list[dict[str, Any]]] = {}
        max_hops = max(1, min(int(graph_hops), 3))
        while bfs:
            cur_eid, dist = bfs.popleft()
            if dist >= max_hops:
                continue
            for edge in edge_adj.get(cur_eid, ()):
                mem_edges_map.setdefault(edge.memory_id, []).append(edge.to_dict())
                nxt = edge.target_entity_id if edge.source_entity_id == cur_eid else edge.source_entity_id
                if nxt not in entity_hop_dist or entity_hop_dist[nxt] > dist + 1:
                    entity_hop_dist[nxt] = dist + 1
                    bfs.append((nxt, dist + 1))

        # Compute 4 raw signals per candidate
        now = time.time()
        lexical_raw: dict[str, float] = {}
        vector_raw: dict[str, float] = {}
        graph_raw: dict[str, float] = {}
        temporal_raw: dict[str, float] = {}

        for mid, (mem, emb) in candidates.items():
            doc_tokens = set(_tokenize(f"{mem.content} {mem.summary} {' '.join(mem.tags)}"))
            overlap = len(q_tokens & doc_tokens)
            lex = (overlap / max(1, len(q_tokens))) if q_tokens else 0.0
            if q_low and q_low in mem.content.lower():
                lex += 0.5
            lexical_raw[mid] = lex

            vec = _cosine_sim(q_emb, emb) if q_tokens else 0.0
            vector_raw[mid] = vec

            ent_dists = [entity_hop_dist[eid] for eid in mem_to_ents.get(mid, set()) if eid in entity_hop_dist]
            g_score = max((1.0 / (1.0 + d) for d in ent_dists), default=0.0)
            if mid in mem_edges_map:
                g_score = max(g_score, 0.45)
            graph_raw[mid] = g_score

            age_days = max(0.0, (now - mem.valid_at) / 86400.0)
            recency = math.exp(-age_days / 30.0)
            temporal_raw[mid] = (0.4 * recency + 0.35 * mem.importance + 0.25 * mem.confidence)

        def _rrf_ranks(scores: Mapping[str, float]) -> dict[str, float]:
            ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
            out: dict[str, float] = {}
            for idx, (mid, val) in enumerate(ordered, start=1):
                out[mid] = (1.0 / (_RRF_K + idx)) if val > 0.0 else 0.0
            return out

        lex_rrf = _rrf_ranks(lexical_raw)
        vec_rrf = _rrf_ranks(vector_raw)
        graph_rrf = _rrf_ranks(graph_raw)
        temp_rrf = _rrf_ranks(temporal_raw)

        fused: list[tuple[float, str]] = []
        for mid in candidates:
            total = (
                0.35 * lex_rrf[mid]
                + 0.30 * vec_rrf[mid]
                + 0.25 * graph_rrf[mid]
                + 0.10 * temp_rrf[mid]
            )
            # Only return candidates with at least some semantic/lexical/graph relevance unless query is empty
            if not q_tokens or lexical_raw[mid] > 0.0 or vector_raw[mid] >= 0.08 or graph_raw[mid] > 0.0:
                fused.append((total, mid))
        fused.sort(key=lambda pair: (-pair[0], pair[1]))
        top_hits = fused[:k_lim]

        if top_hits:
            hit_ids = [mid for _, mid in top_hits]
            with self._lock, self._store.transaction():
                for start in range(0, len(hit_ids), _SQL_IN_CHUNK):
                    chunk = hit_ids[start:start + _SQL_IN_CHUNK]
                    placeholders = ",".join("?" for _ in chunk)
                    self._store.execute(
                        f"UPDATE kg_memories SET access_count = access_count + 1, last_accessed_at = ? "
                        f"WHERE memory_id IN ({placeholders})",
                        (now, *chunk),
                    )

        results: list[dict[str, Any]] = []
        for score, mid in top_hits:
            mem, _ = candidates[mid]
            results.append({
                "memory": mem.to_dict(),
                "score": round(score, 6),
                "score_breakdown": {
                    "lexical": round(lexical_raw[mid], 4),
                    "vector": round(vector_raw[mid], 4),
                    "graph": round(graph_raw[mid], 4),
                    "temporal_importance": round(temporal_raw[mid], 4),
                },
                "graph_edges": mem_edges_map.get(mid, [])[:10],
            })
        return results

    def consolidate(
        self,
        *,
        workspace_id: str = "default",
        similarity_threshold: float = 0.88,
        dry_run: bool = False,
        actor: str | None = None,
    ) -> dict[str, Any]:
        """Deduplicate and merge near-duplicate active memories while preserving citation lineage."""
        ws = str(workspace_id or "default").strip() or "default"
        thresh = max(0.5, min(1.0, float(similarity_threshold)))
        now = time.time()
        with self._lock:
            rows = self._store.fetchall(
                """
                SELECT * FROM kg_memories
                WHERE workspace_id = ? AND deleted = 0 AND invalid_at IS NULL
                ORDER BY confidence DESC, importance DESC, valid_at DESC
                LIMIT 500
                """,
                (ws,),
            )

        items: list[tuple[MemoryNode, list[float]]] = []
        with self._lock:
            for r in rows:
                items.append((self._row_to_memory(r), self._decode_embedding(r)))

        superseded_pairs: list[tuple[str, str]] = []
        consumed: set[str] = set()
        merged_tags: dict[str, list[str]] = {}
        merged_cites: dict[str, list[dict[str, Any]]] = {}

        for i, (keep, keep_emb) in enumerate(items):
            if keep.memory_id in consumed:
                continue
            tags_acc = list(keep.tags)
            cites_acc = list(keep.citations)
            for dup, dup_emb in items[i + 1 :]:
                if dup.memory_id in consumed:
                    continue
                if (keep.scope_type, keep.scope_id, keep.user_id, keep.agent_id, keep.project_id) != (
                    dup.scope_type,
                    dup.scope_id,
                    dup.user_id,
                    dup.agent_id,
                    dup.project_id,
                ):
                    continue
                exact_same = _norm_text(keep.content) == _norm_text(dup.content)
                sim = 1.0 if exact_same else _cosine_sim(keep_emb, dup_emb)
                if sim >= thresh:
                    consumed.add(dup.memory_id)
                    superseded_pairs.append((dup.memory_id, keep.memory_id))
                    for t in dup.tags:
                        if t not in tags_acc and len(tags_acc) < 32:
                            tags_acc.append(t)
                    for c in dup.citations:
                        if c not in cites_acc and len(cites_acc) < 32:
                            cites_acc.append(c)
            if tags_acc != list(keep.tags):
                merged_tags[keep.memory_id] = tags_acc
            if cites_acc != list(keep.citations):
                merged_cites[keep.memory_id] = cites_acc

        if not dry_run and superseded_pairs:
            with self._lock, self._store.transaction():
                for kid, new_tags in merged_tags.items():
                    self._store.execute(
                        "UPDATE kg_memories SET tags_json = ?, updated_at = ? WHERE memory_id = ?",
                        (json.dumps(new_tags), now, kid),
                    )
                for kid, new_cites in merged_cites.items():
                    self._store.execute(
                        "UPDATE kg_memories SET citations_json = ?, updated_at = ? WHERE memory_id = ?",
                        (json.dumps(new_cites), now, kid),
                    )
                for dup_id, keep_id in superseded_pairs:
                    self._store.execute(
                        """
                        UPDATE kg_memories
                        SET invalid_at = COALESCE(invalid_at, ?),
                            expired_at = COALESCE(expired_at, ?),
                            superseded_by = COALESCE(superseded_by, ?),
                            updated_at = ?
                        WHERE memory_id = ?
                        """,
                        (now, now, keep_id, now, dup_id),
                    )
                    self._store.execute(
                        "UPDATE kg_edges SET memory_id = ? WHERE memory_id = ?",
                        (keep_id, dup_id),
                    )
                    self._record_history_locked(
                        workspace_id=ws,
                        memory_id=dup_id,
                        edge_id=None,
                        action="consolidated",
                        actor=actor,
                        detail={"merged_into": keep_id},
                        ts=now,
                    )
            _notify_kg_mutation(ws, "consolidate")

        return {
            "workspace_id": ws,
            "dry_run": bool(dry_run),
            "scanned": len(items),
            "consolidated_count": len(superseded_pairs),
            "pairs": [{"superseded": d, "kept": k} for d, k in superseded_pairs],
        }

    def sync_with_mesh(
        self,
        *,
        workspace_id: str = "default",
        mesh_store: Any = None,
    ) -> dict[str, int]:
        """Bi-directionally replicate workspace KG memories and edges over Mesh CRDT KV."""
        from openprogram.state.mesh_state import get_mesh_state_store

        ms = mesh_store or get_mesh_state_store()
        ws = str(workspace_id or "default").strip() or "default"
        pushed = 0
        imported = 0

        # 1. Push local memories into CRDT namespace 'memory_kg'
        local_memories = self.list_memories(workspace_id=ws, include_invalid=True, limit=500)
        for mem in local_memories:
            self._push_memory_to_mesh(mem, mesh_store=ms)
            pushed += 1

        # 2. Import remote CRDT entries for this workspace
        prefix = f"{ws}:"
        entries = ms.list_crdt(namespace="memory_kg")
        with self._lock, self._store.transaction():
            for entry in entries:
                if not str(entry.key).startswith(prefix) or not isinstance(entry.value, Mapping):
                    continue
                mdata = entry.value.get("memory")
                if not isinstance(mdata, Mapping) or not mdata.get("memory_id"):
                    continue
                mid = str(mdata["memory_id"]).strip()
                if not mid:
                    continue
                mdata_ws = str(mdata.get("workspace_id") or "").strip()
                if mdata_ws and mdata_ws != ws:
                    continue
                try:
                    remote_updated = float(_validate_finite_float(mdata.get("updated_at") or 0.0, "updated_at"))
                    conf_val = float(_validate_finite_float(mdata.get("confidence", 1.0), "confidence"))
                    imp_val = float(_validate_finite_float(mdata.get("importance", 0.5), "importance"))
                    val_ts = float(_validate_finite_float(mdata.get("valid_at", time.time()), "valid_at"))
                    rec_ts = float(_validate_finite_float(mdata.get("recorded_at", time.time()), "recorded_at"))
                    last_acc = _validate_finite_float(mdata.get("last_accessed_at"), "last_accessed_at", allow_none=True)
                    inval_ts = _validate_finite_float(mdata.get("invalid_at"), "invalid_at", allow_none=True)
                    exp_ts = _validate_finite_float(mdata.get("expired_at"), "expired_at", allow_none=True)
                except (TypeError, ValueError):
                    continue

                existing = self._store.fetchone(
                    "SELECT memory_id, workspace_id, updated_at FROM kg_memories WHERE memory_id = ?",
                    (mid,),
                )
                if existing is not None:
                    if str(existing["workspace_id"] or "") != ws:
                        continue
                    if float(existing["updated_at"] or 0.0) >= remote_updated:
                        continue

                is_deleted = bool(entry.deleted or mdata.get("deleted", False))
                raw_content = str(mdata.get("content") or "")
                taint_tier = str(mdata.get("taint_tier") or "trusted_owner")
                if not is_deleted:
                    try:
                        content_str, screened_taint = self._screen_memory_content(
                            raw_content,
                            workspace_id=ws,
                            session_id=None,
                            allow_tainted_session=True,
                        )
                        if taint_tier not in TIER_RANK:
                            taint_tier = screened_taint
                        clean_summary = self._screen_aux_text(
                            mdata.get("summary") or "",
                            workspace_id=ws,
                            field_name="remote.summary",
                        )
                        clean_tags = [
                            t_val
                            for raw_t in (mdata.get("tags") or ())[:32]
                            if (t_val := self._screen_aux_text(raw_t, workspace_id=ws, field_name="remote.tag", max_chars=256))
                        ]
                        clean_meta = self._screen_metadata(dict(mdata.get("metadata") or {}), workspace_id=ws)
                        clean_cites = self._screen_metadata(
                            [dict(c) for c in (mdata.get("citations") or ())[:32] if isinstance(c, Mapping)],
                            workspace_id=ws,
                        )
                    except (PermissionError, ValueError):
                        _log.warning("mesh sync rejected tainted/invalid remote memory %s in %s", mid, ws)
                        continue
                else:
                    content_str = raw_content
                    clean_summary = ""
                    clean_tags = []
                    clean_meta = {}
                    clean_cites = []

                emb = compute_text_embedding(content_str) if content_str else []
                mtype = str(mdata.get("memory_type") or "semantic").strip().lower()
                if mtype not in VALID_MEMORY_TYPES:
                    mtype = "semantic"
                stype = str(mdata.get("scope_type") or "workspace").strip().lower()
                if stype not in VALID_SCOPES:
                    stype = "workspace"

                self._store.execute(
                    """
                    INSERT INTO kg_memories (
                        memory_id, workspace_id, org_id, scope_type, scope_id,
                        user_id, agent_id, session_id, project_id, memory_type,
                        content, content_norm, summary, tags_json, metadata_json,
                        citations_json, embedding_json, confidence, importance,
                        access_count, last_accessed_at, valid_at, invalid_at,
                        recorded_at, expired_at, superseded_by, taint_tier, deleted, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(memory_id) DO UPDATE SET
                        content = excluded.content,
                        content_norm = excluded.content_norm,
                        summary = excluded.summary,
                        tags_json = excluded.tags_json,
                        metadata_json = excluded.metadata_json,
                        citations_json = excluded.citations_json,
                        embedding_json = excluded.embedding_json,
                        invalid_at = excluded.invalid_at,
                        expired_at = excluded.expired_at,
                        superseded_by = excluded.superseded_by,
                        deleted = excluded.deleted,
                        updated_at = excluded.updated_at
                    """,
                    (
                        mid,
                        ws,
                        mdata.get("org_id"),
                        stype,
                        str(mdata.get("scope_id") or ws),
                        mdata.get("user_id"),
                        mdata.get("agent_id"),
                        mdata.get("session_id"),
                        mdata.get("project_id"),
                        mtype,
                        content_str,
                        _norm_text(content_str),
                        clean_summary,
                        json.dumps(clean_tags, allow_nan=False),
                        json.dumps(clean_meta, allow_nan=False),
                        json.dumps(clean_cites, allow_nan=False),
                        json.dumps(emb, allow_nan=False),
                        max(0.0, min(1.0, conf_val)),
                        max(0.0, min(1.0, imp_val)),
                        max(0, int(mdata.get("access_count", 0) or 0)),
                        last_acc,
                        val_ts,
                        inval_ts,
                        rec_ts,
                        exp_ts,
                        mdata.get("superseded_by"),
                        taint_tier,
                        int(is_deleted),
                        remote_updated or time.time(),
                    ),
                )
                id_map: dict[str, str] = {}
                if not is_deleted:
                    for ent in (entry.value.get("entities") or ())[:_MAX_ENTITIES]:
                        if isinstance(ent, Mapping) and ent.get("display_name"):
                            try:
                                ent_name = self._screen_aux_text(
                                    ent["display_name"],
                                    workspace_id=ws,
                                    field_name="remote.entity",
                                    max_chars=256,
                                )
                                ent_seen = float(_validate_finite_float(ent.get("last_seen_at") or time.time(), "last_seen_at"))
                            except (PermissionError, ValueError):
                                continue
                            if not ent_name:
                                continue
                            local_eid = self._upsert_entity_locked(
                                workspace_id=ws,
                                name=ent_name,
                                entity_type=str(ent.get("entity_type") or "concept"),
                                ts=ent_seen,
                            )
                            if ent.get("entity_id"):
                                id_map[str(ent["entity_id"])] = local_eid
                            self._store.execute(
                                "INSERT INTO kg_memory_entities (memory_id, entity_id) VALUES (?, ?) ON CONFLICT(memory_id, entity_id) DO NOTHING",
                                (mid, local_eid),
                            )
                    for ed in (entry.value.get("edges") or ())[:_MAX_TRIPLES]:
                        if not isinstance(ed, Mapping) or not ed.get("edge_id"):
                            continue
                        eid = str(ed["edge_id"]).strip()
                        if not eid:
                            continue
                        existing_edge = self._store.fetchone("SELECT workspace_id FROM kg_edges WHERE edge_id = ?", (eid,))
                        if existing_edge is not None and str(existing_edge["workspace_id"] or "") != ws:
                            continue
                        try:
                            fact_str = self._screen_aux_text(
                                ed.get("fact_text") or "",
                                workspace_id=ws,
                                field_name="remote.fact_text",
                                max_chars=1024,
                            )
                            ed_conf = float(_validate_finite_float(ed.get("confidence", 1.0), "edge.confidence"))
                            ed_val = float(_validate_finite_float(ed.get("valid_at", time.time()), "edge.valid_at"))
                            ed_rec = float(_validate_finite_float(ed.get("recorded_at", time.time()), "edge.recorded_at"))
                            ed_inval = _validate_finite_float(ed.get("invalid_at"), "edge.invalid_at", allow_none=True)
                            ed_exp = _validate_finite_float(ed.get("expired_at"), "edge.expired_at", allow_none=True)
                        except (PermissionError, ValueError):
                            continue
                        src = id_map.get(str(ed.get("source_entity_id") or ""), str(ed.get("source_entity_id") or ""))
                        tgt = id_map.get(str(ed.get("target_entity_id") or ""), str(ed.get("target_entity_id") or ""))
                        self._store.execute(
                            """
                            INSERT INTO kg_edges (
                                edge_id, workspace_id, source_entity_id, relation, target_entity_id,
                                fact_text, memory_id, confidence, valid_at, invalid_at,
                                recorded_at, expired_at, superseded_by, attributes_json
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(edge_id) DO UPDATE SET
                                invalid_at = excluded.invalid_at,
                                expired_at = excluded.expired_at,
                                superseded_by = excluded.superseded_by
                            """,
                            (
                                eid,
                                ws,
                                src,
                                str(ed.get("relation") or "related_to"),
                                tgt,
                                fact_str,
                                mid,
                                max(0.0, min(1.0, ed_conf)),
                                ed_val,
                                ed_inval,
                                ed_rec,
                                ed_exp,
                                ed.get("superseded_by"),
                                json.dumps(self._screen_metadata(dict(ed.get("attributes") or {}), workspace_id=ws), allow_nan=False),
                            ),
                        )
                imported += 1

        if imported > 0:
            _notify_kg_mutation(ws, "sync_with_mesh")
        return {"pushed": pushed, "imported": imported}

    def purge_workspace(self, workspace_id: str, *, dry_run: bool = False) -> dict[str, int]:
        """Purge all memories, entities, edges, links, and history for *workspace_id*."""
        ws = str(workspace_id or "").strip()
        if not ws:
            raise ValueError("workspace_id is required")
        purged_mids: list[str] = []
        now = time.time()
        with self._lock, self._store.transaction():
            mem_cnt = int(
                (self._store.fetchone("SELECT COUNT(*) AS c FROM kg_memories WHERE workspace_id = ?", (ws,)) or {"c": 0})["c"]
            )
            ent_cnt = int(
                (self._store.fetchone("SELECT COUNT(*) AS c FROM kg_entities WHERE workspace_id = ?", (ws,)) or {"c": 0})["c"]
            )
            edge_cnt = int(
                (self._store.fetchone("SELECT COUNT(*) AS c FROM kg_edges WHERE workspace_id = ?", (ws,)) or {"c": 0})["c"]
            )
            hist_cnt = int(
                (self._store.fetchone("SELECT COUNT(*) AS c FROM kg_history WHERE workspace_id = ?", (ws,)) or {"c": 0})["c"]
            )
            if not dry_run:
                purged_mids = [
                    str(r["memory_id"])
                    for r in self._store.fetchall("SELECT memory_id FROM kg_memories WHERE workspace_id = ?", (ws,))
                ]
                self._store.execute(
                    "DELETE FROM kg_memory_entities WHERE memory_id IN (SELECT memory_id FROM kg_memories WHERE workspace_id = ?)",
                    (ws,),
                )
                self._store.execute("DELETE FROM kg_edges WHERE workspace_id = ?", (ws,))
                self._store.execute("DELETE FROM kg_history WHERE workspace_id = ?", (ws,))
                self._store.execute("DELETE FROM kg_entities WHERE workspace_id = ?", (ws,))
                self._store.execute("DELETE FROM kg_memories WHERE workspace_id = ?", (ws,))
        if not dry_run and purged_mids:
            for mid in purged_mids:
                self._emit_mesh_tombstone(ws, mid, ts=now)
        if not dry_run and (mem_cnt or ent_cnt or edge_cnt):
            _notify_kg_mutation(ws, "purge_workspace")
        return {
            "memories": mem_cnt,
            "entities": ent_cnt,
            "edges": edge_cnt,
            "history": hist_cnt,
        }


_KG_LOCK = threading.Lock()
_DEFAULT_KG: BiTemporalKnowledgeGraph | None = None
_DEFAULT_KG_STATE_DIR: str | None = None


def has_initialized_knowledge_graph() -> bool:
    """Return True if a BiTemporalKnowledgeGraph is already active in-process or persisted on disk."""
    cur_dir = str(get_state_dir())
    with _KG_LOCK:
        if _DEFAULT_KG is not None and _DEFAULT_KG_STATE_DIR == cur_dir:
            return True
    if configured_relational_dialect() == "postgres":
        return True
    return (get_state_dir() / "memory" / "knowledge_graph.sqlite").exists()


def get_knowledge_graph() -> BiTemporalKnowledgeGraph:
    """Return process singleton BiTemporalKnowledgeGraph, rebinding if state dir changes."""
    global _DEFAULT_KG, _DEFAULT_KG_STATE_DIR
    cur_dir = str(get_state_dir())
    with _KG_LOCK:
        if _DEFAULT_KG is not None and _DEFAULT_KG_STATE_DIR != cur_dir:
            try:
                _DEFAULT_KG.close()
            except Exception:
                _log.debug("failed closing stale BiTemporalKnowledgeGraph", exc_info=True)
            _DEFAULT_KG = None
        if _DEFAULT_KG is None:
            _DEFAULT_KG = BiTemporalKnowledgeGraph()
            _DEFAULT_KG_STATE_DIR = cur_dir
        return _DEFAULT_KG


def reset_knowledge_graph() -> None:
    global _DEFAULT_KG, _DEFAULT_KG_STATE_DIR
    with _KG_LOCK:
        old = _DEFAULT_KG
        _DEFAULT_KG = None
        _DEFAULT_KG_STATE_DIR = None
    if old is not None:
        old.close()


__all__ = [
    "BiTemporalKnowledgeGraph",
    "EntityNode",
    "FUNCTIONAL_RELATIONS",
    "GraphEdge",
    "MemoryNode",
    "MemoryType",
    "VALID_MEMORY_TYPES",
    "VALID_SCOPES",
    "compute_text_embedding",
    "extract_triples",
    "get_knowledge_graph",
    "has_initialized_knowledge_graph",
    "reset_knowledge_graph",
]
