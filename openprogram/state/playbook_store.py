"""SQLite + PostgreSQL dual-dialect store for distilled procedural playbooks & execution telemetry."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Mapping, Sequence

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)
from openprogram.state.secrets.removal import PIIRedactionPolicy, PIIRedactor, is_secret_field_name

_PLAYBOOK_SECRET_REDACTOR = PIIRedactor(
    PIIRedactionPolicy(
        redact_emails=False,
        redact_phones=False,
        redact_ssn=False,
        redact_credit_cards=False,
        redact_ipv4=False,
        redact_jwts=False,
        redact_secrets=True,
    )
)


def _scrub_playbook_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        if value.get("redacted") is True:
            return dict(value)
        return {
            k: (
                dict(v)
                if isinstance(v, Mapping) and v.get("redacted") is True
                else (
                    "[secret removed]"
                    if is_secret_field_name(k)
                    else _scrub_playbook_value(v)
                )
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_scrub_playbook_value(item) for item in value]
    if isinstance(value, str):
        return _PLAYBOOK_SECRET_REDACTOR.redact(value)
    return value

_SQL_V1_SQLITE = """
CREATE TABLE IF NOT EXISTS distilled_playbooks (
    playbook_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    org_id TEXT,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    trigger_keywords_json TEXT NOT NULL DEFAULT '[]',
    trigger_embedding_json TEXT NOT NULL DEFAULT '[]',
    steps_json TEXT NOT NULL DEFAULT '[]',
    preconditions_json TEXT NOT NULL DEFAULT '[]',
    verification_contract_json TEXT NOT NULL DEFAULT '{}',
    source_ids_json TEXT NOT NULL DEFAULT '[]',
    allowed_tools_json TEXT NOT NULL DEFAULT '[]',
    success_count INTEGER NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'draft',
    gate_verdict_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(workspace_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_playbooks_ws_status
    ON distilled_playbooks(workspace_id, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_playbooks_ws_slug
    ON distilled_playbooks(workspace_id, slug);

CREATE TABLE IF NOT EXISTS playbook_executions (
    exec_id TEXT PRIMARY KEY,
    playbook_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL DEFAULT 'default',
    session_id TEXT,
    outcome TEXT NOT NULL,
    score REAL NOT NULL DEFAULT 0.0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms REAL NOT NULL DEFAULT 0.0,
    notes TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pb_exec_pb_ts
    ON playbook_executions(playbook_id, created_at DESC);
"""

_SQL_V1_POSTGRES = (
    _SQL_V1_SQLITE
    .replace(" REAL NOT NULL", " DOUBLE PRECISION NOT NULL")
    .replace(" REAL,", " DOUBLE PRECISION,")
    .replace(" REAL\n", " DOUBLE PRECISION\n")
)

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create distilled_playbooks and playbook_executions tables",
        sql_sqlite=_SQL_V1_SQLITE,
        sql_postgres=_SQL_V1_POSTGRES,
    ),
)

VALID_PLAYBOOK_STATUSES = frozenset({"draft", "promoted", "archived"})
VALID_PLAYBOOK_OUTCOMES = frozenset({"success", "failure", "partial"})

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")
_SLUG_BAD_RE = re.compile(r"[^a-z0-9_-]+")

_STORE_LOCK = threading.Lock()
_DEFAULT_PLAYBOOK_STORE: PlaybookStore | None = None


def _finite_float(val: Any, default: float = 0.0, *, minimum: float | None = None, maximum: float | None = None) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    if minimum is not None:
        num = max(minimum, num)
    if maximum is not None:
        num = min(maximum, num)
    return num


def _require_finite(val: Any, name: str, *, minimum: float | None = None, maximum: float | None = None) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be numeric")
    num = float(val)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite")
    if minimum is not None and num < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and num > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return num


def normalize_slug(raw: str) -> str:
    """Normalize a playbook slug to bounded ``[a-z0-9_-]`` identifier."""
    cleaned = _SLUG_BAD_RE.sub("-", str(raw or "").strip().lower()).strip("-_")
    if not cleaned:
        return "playbook"
    return cleaned[:64]


def _tokenize(text: str) -> list[str]:
    return [tok.lower() for tok in _TOKEN_RE.findall(str(text or "")) if tok]


def compute_text_embedding(text: str, dims: int = 64) -> list[float]:
    """Compute a deterministic SHA-256 hashed word + char-trigram L2-normalized embedding."""
    vec = [0.0] * max(8, int(dims))
    tokens = _tokenize(text)
    if not tokens:
        return vec
    features: list[tuple[str, float]] = []
    for tok in tokens:
        features.append((f"w:{tok}", 1.0))
        if len(tok) >= 3:
            for i in range(len(tok) - 2):
                features.append((f"3g:{tok[i:i + 3]}", 0.45))
    for feat, weight in features:
        digest = hashlib.sha256(feat.encode("utf-8")).digest()
        bucket = int.from_bytes(digest[:4], "big") % len(vec)
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[bucket] += sign * weight
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return [0.0] * len(vec)
    return [round(v / norm, 6) for v in vec]


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Bounded cosine similarity mapped into ``[0.0, 1.0]``."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for va, vb in zip(a, b):
        fa = _finite_float(va, 0.0)
        fb = _finite_float(vb, 0.0)
        dot += fa * fb
        na += fa * fa
        nb += fb * fb
    denom = math.sqrt(na) * math.sqrt(nb)
    if denom <= 1e-12:
        return 0.0
    return max(0.0, min(1.0, dot / denom))


def render_skill_markdown(playbook: Mapping[str, Any]) -> str:
    """Render a YAML-free procedural skill markdown body for prompt & skills-registry exposure."""
    title = str(playbook.get("title") or playbook.get("slug") or "Distilled Playbook")
    desc = str(playbook.get("description") or "").strip()
    preconditions = [str(p) for p in (playbook.get("preconditions") or ()) if str(p).strip()]
    steps = list(playbook.get("steps") or ())
    contract = dict(playbook.get("verification_contract") or {})
    allowed_tools = [str(t) for t in (playbook.get("allowed_tools") or ()) if str(t).strip()]

    lines = [f"# {title}"]
    if desc:
        lines.append("")
        lines.append(desc)
    if allowed_tools:
        lines.append("")
        lines.append(f"**Recommended tools**: {', '.join(allowed_tools)}")
    if preconditions:
        lines.append("")
        lines.append("## Preconditions")
        for pre in preconditions:
            lines.append(f"- {pre}")
    if steps:
        lines.append("")
        lines.append("## Procedure")
        for idx, step in enumerate(steps, start=1):
            if not isinstance(step, Mapping):
                lines.append(f"{idx}. {step}")
                continue
            name = str(step.get("action") or step.get("name") or f"step_{idx}")
            tool = str(step.get("tool") or "").strip()
            deps = [str(d) for d in (step.get("depends_on") or ()) if str(d).strip()]
            summary = str(step.get("summary") or step.get("expected_outcome") or "").strip()
            head = f"{idx}. `{tool}` — {name}" if tool and tool != name else f"{idx}. {name}"
            if deps:
                head += f" (after {', '.join(deps)})"
            if summary:
                head += f": {summary[:220]}"
            lines.append(head)
    if contract:
        lines.append("")
        lines.append("## Verification Contract")
        req_tests = contract.get("required_tests") or ()
        if req_tests:
            lines.append(f"- Passing checks: {', '.join(str(t) for t in req_tests)}")
        avoid = contract.get("avoid_patterns") or ()
        if avoid:
            lines.append("- Known pitfalls to avoid:")
            for item in avoid[:5]:
                lines.append(f"  - {str(item)[:220]}")
        min_score = contract.get("min_verifier_score")
        if min_score is not None:
            lines.append(f"- Target verifier score >= {min_score}")
    return "\n".join(lines).strip()


def _decode_json(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, type(default)):
        return raw
    if isinstance(raw, str):
        try:
            decoded = json.loads(raw)
            return decoded if isinstance(decoded, type(default)) else default
        except ValueError:
            return default
    return default


@dataclass(frozen=True)
class PlaybookMatch:
    """Ranked semantic search hit for a distilled playbook."""

    playbook: dict[str, Any]
    match_score: float


class PlaybookStore:
    """Thread-safe SQLite + PostgreSQL repository for distilled procedural playbooks."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        resolved = Path(db_path) if db_path is not None else self._default_path()
        self.db_path = resolved
        if store is not None:
            self._store = store
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            self._store = open_relational_store("playbooks", resolved)
        self._store.apply_migrations("playbooks", _MIGRATIONS)

    @staticmethod
    def _default_path() -> Path:
        return get_state_dir() / "evals" / "playbooks.sqlite"

    @staticmethod
    def _row_to_playbook(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "playbook_id": str(row["playbook_id"]),
            "workspace_id": str(row["workspace_id"]),
            "org_id": row["org_id"],
            "slug": str(row["slug"]),
            "title": str(row["title"]),
            "description": str(row["description"] or ""),
            "trigger_keywords": _decode_json(row.get("trigger_keywords_json"), []),
            "trigger_embedding": _decode_json(row.get("trigger_embedding_json"), []),
            "steps": _decode_json(row.get("steps_json"), []),
            "preconditions": _decode_json(row.get("preconditions_json"), []),
            "verification_contract": _decode_json(row.get("verification_contract_json"), {}),
            "source_ids": _decode_json(row.get("source_ids_json"), []),
            "allowed_tools": _decode_json(row.get("allowed_tools_json"), []),
            "success_count": int(row.get("success_count") or 0),
            "failure_count": int(row.get("failure_count") or 0),
            "version": int(row.get("version") or 1),
            "status": str(row.get("status") or "draft"),
            "gate_verdict": _decode_json(row.get("gate_verdict_json"), {}),
            "created_at": _finite_float(row.get("created_at"), 0.0),
            "updated_at": _finite_float(row.get("updated_at"), 0.0),
        }

    @staticmethod
    def _row_to_execution(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "exec_id": str(row["exec_id"]),
            "playbook_id": str(row["playbook_id"]),
            "workspace_id": str(row["workspace_id"]),
            "session_id": row.get("session_id"),
            "outcome": str(row["outcome"]),
            "score": _finite_float(row.get("score"), 0.0),
            "cost_usd": _finite_float(row.get("cost_usd"), 0.0),
            "latency_ms": _finite_float(row.get("latency_ms"), 0.0),
            "notes": str(row.get("notes") or ""),
            "created_at": _finite_float(row.get("created_at"), 0.0),
        }

    def create_playbook(
        self,
        *,
        workspace_id: str = "default",
        org_id: str | None = None,
        slug: str,
        title: str,
        description: str = "",
        trigger_keywords: Sequence[str] = (),
        trigger_embedding: Sequence[float] | None = None,
        steps: Sequence[Mapping[str, Any]] = (),
        preconditions: Sequence[str] = (),
        verification_contract: Mapping[str, Any] | None = None,
        source_ids: Sequence[str] = (),
        allowed_tools: Sequence[str] = (),
        status: str = "draft",
        gate_verdict: Mapping[str, Any] | None = None,
        upsert: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Persist a new distilled playbook (or update in place when ``upsert=True``)."""
        ws = str(workspace_id or "default").strip() or "default"
        clean_title = str(_scrub_playbook_value(str(title or "").strip()[:256])).strip()[:256]
        if not clean_title:
            raise ValueError("title is required")
        clean_desc = str(_scrub_playbook_value(str(description or "").strip()[:4096])).strip()[:4096]
        eff_status = str(status or "draft").strip().lower()
        if eff_status not in VALID_PLAYBOOK_STATUSES:
            raise ValueError(f"unsupported playbook status: {eff_status!r}")
        base_slug = normalize_slug(str(_scrub_playbook_value(slug)) if slug else clean_title)
        kw_list = list(
            dict.fromkeys(
                str(_scrub_playbook_value(str(k))).strip().lower()[:64]
                for k in trigger_keywords
                if str(k).strip()
            )
        )[:32]
        emb = (
            [float(x) for x in trigger_embedding]
            if trigger_embedding is not None
            else compute_text_embedding(f"{clean_title} {clean_desc} {' '.join(kw_list)}")
        )
        steps_list = [_scrub_playbook_value(dict(s)) for s in steps]
        pre_list = [str(_scrub_playbook_value(str(p)))[:512] for p in preconditions if str(p).strip()]
        ver_dict = _scrub_playbook_value(dict(verification_contract or {}))
        src_list = list(dict.fromkeys(str(s).strip() for s in source_ids if str(s).strip()))[:64]
        tools_list = list(dict.fromkeys(str(t).strip() for t in allowed_tools if str(t).strip()))[:64]
        verdict_dict = _scrub_playbook_value(dict(gate_verdict or {}))
        ts = float(now if now is not None else time.time())

        with self._lock, self._store.transaction():
            existing = self.get_by_slug(base_slug, workspace_id=ws)
            if existing is not None:
                if upsert:
                    merged_sources = list(dict.fromkeys([*existing["source_ids"], *src_list]))[:64]
                    return self._update_playbook_in_tx(
                        existing["playbook_id"],
                        workspace_id=ws,
                        title=clean_title,
                        description=clean_desc,
                        trigger_keywords=kw_list or existing["trigger_keywords"],
                        trigger_embedding=emb,
                        steps=steps_list or existing["steps"],
                        preconditions=pre_list or existing["preconditions"],
                        verification_contract=ver_dict or existing["verification_contract"],
                        source_ids=merged_sources,
                        allowed_tools=tools_list or existing["allowed_tools"],
                        status=eff_status,
                        gate_verdict=verdict_dict or existing["gate_verdict"],
                        bump_version=True,
                        now=ts,
                    )  # type: ignore[return-value]
                # Disambiguate colliding slug rather than crashing non-upsert creates
                cand_slug = base_slug[:55]
                suffix = 2
                while self.get_by_slug(f"{cand_slug}-{suffix}", workspace_id=ws) is not None:
                    suffix += 1
                base_slug = f"{cand_slug}-{suffix}"

            pb_id = f"pb_{secrets.token_hex(8)}"
            self._store.execute(
                "INSERT INTO distilled_playbooks ("
                "playbook_id, workspace_id, org_id, slug, title, description, "
                "trigger_keywords_json, trigger_embedding_json, steps_json, preconditions_json, "
                "verification_contract_json, source_ids_json, allowed_tools_json, "
                "success_count, failure_count, version, status, gate_verdict_json, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 1, ?, ?, ?, ?)",
                (
                    pb_id,
                    ws,
                    org_id,
                    base_slug,
                    clean_title,
                    clean_desc,
                    json.dumps(kw_list),
                    json.dumps(emb),
                    json.dumps(steps_list),
                    json.dumps(pre_list),
                    json.dumps(ver_dict),
                    json.dumps(src_list),
                    json.dumps(tools_list),
                    eff_status,
                    json.dumps(verdict_dict),
                    ts,
                    ts,
                ),
            )
            doc = self.get_playbook(pb_id, workspace_id=ws)
            assert doc is not None
            return doc

    def update_playbook(
        self,
        playbook_id: str,
        *,
        workspace_id: str | None = None,
        title: str | None = None,
        description: str | None = None,
        trigger_keywords: Sequence[str] | None = None,
        trigger_embedding: Sequence[float] | None = None,
        steps: Sequence[Mapping[str, Any]] | None = None,
        preconditions: Sequence[str] | None = None,
        verification_contract: Mapping[str, Any] | None = None,
        source_ids: Sequence[str] | None = None,
        allowed_tools: Sequence[str] | None = None,
        status: str | None = None,
        gate_verdict: Mapping[str, Any] | None = None,
        bump_version: bool = False,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        with self._lock, self._store.transaction():
            return self._update_playbook_in_tx(
                playbook_id,
                workspace_id=workspace_id,
                title=title,
                description=description,
                trigger_keywords=trigger_keywords,
                trigger_embedding=trigger_embedding,
                steps=steps,
                preconditions=preconditions,
                verification_contract=verification_contract,
                source_ids=source_ids,
                allowed_tools=allowed_tools,
                status=status,
                gate_verdict=gate_verdict,
                bump_version=bump_version,
                now=now,
            )

    def _update_playbook_in_tx(
        self,
        playbook_id: str,
        *,
        workspace_id: str | None = None,
        title: str | None = None,
        description: str | None = None,
        trigger_keywords: Sequence[str] | None = None,
        trigger_embedding: Sequence[float] | None = None,
        steps: Sequence[Mapping[str, Any]] | None = None,
        preconditions: Sequence[str] | None = None,
        verification_contract: Mapping[str, Any] | None = None,
        source_ids: Sequence[str] | None = None,
        allowed_tools: Sequence[str] | None = None,
        status: str | None = None,
        gate_verdict: Mapping[str, Any] | None = None,
        bump_version: bool = False,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        ts = float(now if now is not None else time.time())
        existing = self.get_playbook(playbook_id, workspace_id=workspace_id)
        if existing is None:
            return None

        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [ts]

        new_title = (
            str(_scrub_playbook_value(str(title).strip()[:256])).strip()[:256]
            if title is not None
            else existing["title"]
        )
        new_desc = (
            str(_scrub_playbook_value(str(description).strip()[:4096])).strip()[:4096]
            if description is not None
            else existing["description"]
        )
        new_kw = (
            list(
                dict.fromkeys(
                    str(_scrub_playbook_value(str(k))).strip().lower()[:64]
                    for k in trigger_keywords
                    if str(k).strip()
                )
            )[:32]
            if trigger_keywords is not None
            else existing["trigger_keywords"]
        )
        if title is not None:
            if not new_title:
                raise ValueError("title cannot be empty")
            sets.append("title = ?")
            params.append(new_title)
        if description is not None:
            sets.append("description = ?")
            params.append(new_desc)
        if trigger_keywords is not None:
            sets.append("trigger_keywords_json = ?")
            params.append(json.dumps(new_kw))
        if trigger_embedding is not None:
            sets.append("trigger_embedding_json = ?")
            params.append(json.dumps([float(x) for x in trigger_embedding]))
        elif title is not None or description is not None or trigger_keywords is not None:
            emb = compute_text_embedding(f"{new_title} {new_desc} {' '.join(new_kw)}")
            sets.append("trigger_embedding_json = ?")
            params.append(json.dumps(emb))
        if steps is not None:
            sets.append("steps_json = ?")
            params.append(json.dumps([_scrub_playbook_value(dict(s)) for s in steps]))
        if preconditions is not None:
            sets.append("preconditions_json = ?")
            params.append(json.dumps([str(_scrub_playbook_value(str(p)))[:512] for p in preconditions if str(p).strip()]))
        if verification_contract is not None:
            sets.append("verification_contract_json = ?")
            params.append(json.dumps(_scrub_playbook_value(dict(verification_contract))))
        if source_ids is not None:
            sets.append("source_ids_json = ?")
            params.append(json.dumps(list(dict.fromkeys(str(s).strip() for s in source_ids if str(s).strip()))[:64]))
        if allowed_tools is not None:
            sets.append("allowed_tools_json = ?")
            params.append(json.dumps(list(dict.fromkeys(str(t).strip() for t in allowed_tools if str(t).strip()))[:64]))
        if status is not None:
            eff_status = str(status).strip().lower()
            if eff_status not in VALID_PLAYBOOK_STATUSES:
                raise ValueError(f"unsupported playbook status: {eff_status!r}")
            sets.append("status = ?")
            params.append(eff_status)
        if gate_verdict is not None:
            sets.append("gate_verdict_json = ?")
            params.append(json.dumps(_scrub_playbook_value(dict(gate_verdict))))
        if bump_version:
            sets.append("version = version + 1")

        params.append(playbook_id)
        where = "playbook_id = ?"
        if workspace_id is not None:
            where += " AND workspace_id = ?"
            params.append(workspace_id)
        self._store.execute(
            f"UPDATE distilled_playbooks SET {', '.join(sets)} WHERE {where}",
            tuple(params),
        )
        return self.get_playbook(playbook_id, workspace_id=workspace_id)

    def get_playbook(self, playbook_id: str, *, workspace_id: str | None = None) -> dict[str, Any] | None:
        if workspace_id is not None:
            row = self._store.fetchone(
                "SELECT * FROM distilled_playbooks WHERE playbook_id = ? AND workspace_id = ?",
                (playbook_id, workspace_id),
            )
        else:
            row = self._store.fetchone(
                "SELECT * FROM distilled_playbooks WHERE playbook_id = ?",
                (playbook_id,),
            )
        return self._row_to_playbook(row) if row is not None else None

    def get_by_slug(self, slug: str, *, workspace_id: str = "default") -> dict[str, Any] | None:
        ws = str(workspace_id or "default").strip() or "default"
        row = self._store.fetchone(
            "SELECT * FROM distilled_playbooks WHERE workspace_id = ? AND slug = ?",
            (ws, normalize_slug(slug)),
        )
        return self._row_to_playbook(row) if row is not None else None

    def list_playbooks(
        self,
        *,
        workspace_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(workspace_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(str(status).strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(int(limit), 500))
        params.append(lim)
        rows = self._store.fetchall(
            f"SELECT * FROM distilled_playbooks {where} ORDER BY updated_at DESC, playbook_id ASC LIMIT ?",
            tuple(params),
        )
        return [self._row_to_playbook(r) for r in rows]

    def delete_playbook(self, playbook_id: str, *, workspace_id: str | None = None) -> bool:
        with self._lock, self._store.transaction():
            if workspace_id is not None:
                row = self._store.fetchone(
                    "SELECT playbook_id FROM distilled_playbooks WHERE playbook_id = ? AND workspace_id = ?",
                    (playbook_id, workspace_id),
                )
            else:
                row = self._store.fetchone(
                    "SELECT playbook_id FROM distilled_playbooks WHERE playbook_id = ?",
                    (playbook_id,),
                )
            if row is None:
                return False
            self._store.execute("DELETE FROM playbook_executions WHERE playbook_id = ?", (playbook_id,))
            self._store.execute("DELETE FROM distilled_playbooks WHERE playbook_id = ?", (playbook_id,))
            return True

    def search_playbooks(
        self,
        query: str,
        *,
        workspace_id: str = "default",
        status: str | None = "promoted",
        limit: int = 5,
        min_score: float = 0.12,
    ) -> list[dict[str, Any]]:
        """Hybrid embedding + keyword similarity search over workspace playbooks."""
        q_text = str(query or "").strip()
        if not q_text:
            return []
        q_emb = compute_text_embedding(q_text)
        q_tokens = set(_tokenize(q_text))
        candidates = self.list_playbooks(workspace_id=workspace_id, status=status, limit=250)
        scored: list[dict[str, Any]] = []
        for pb in candidates:
            pb_emb = pb.get("trigger_embedding") or compute_text_embedding(
                f"{pb['title']} {pb['description']} {' '.join(pb['trigger_keywords'])}"
            )
            cos = cosine_similarity(q_emb, pb_emb)
            pb_tokens = set(_tokenize(f"{pb['title']} {pb['description']}")) | {
                str(k).lower() for k in pb.get("trigger_keywords") or ()
            }
            if q_tokens and pb_tokens:
                jaccard = len(q_tokens & pb_tokens) / float(len(q_tokens | pb_tokens))
            else:
                jaccard = 0.0
            succ = int(pb.get("success_count") or 0)
            fail = int(pb.get("failure_count") or 0)
            reliability = (succ + 1.0) / float(succ + fail + 2.0)
            base_sim = 0.65 * cos + 0.35 * jaccard
            # Keep pure similarity bounded in [0, 1] while slightly preferring proven playbooks
            final_score = round(min(1.0, base_sim * (0.85 + 0.15 * reliability)), 6)
            if final_score >= float(min_score):
                hit = dict(pb)
                hit["match_score"] = final_score
                scored.append(hit)
        scored.sort(key=lambda item: (-float(item["match_score"]), -int(item["success_count"]), item["playbook_id"]))
        return scored[: max(1, min(int(limit), 50))]

    def record_execution(
        self,
        playbook_id: str,
        *,
        workspace_id: str = "default",
        session_id: str | None = None,
        outcome: str = "success",
        score: float = 1.0,
        cost_usd: float = 0.0,
        latency_ms: float = 0.0,
        notes: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Record a playbook usage episode & update empirical success/failure counters."""
        eff_outcome = str(outcome or "").strip().lower()
        if eff_outcome not in VALID_PLAYBOOK_OUTCOMES:
            raise ValueError(f"unsupported playbook outcome: {eff_outcome!r}")
        sc = _require_finite(score, "score", minimum=0.0, maximum=1.0)
        cost = _require_finite(cost_usd, "cost_usd", minimum=0.0)
        lat = _require_finite(latency_ms, "latency_ms", minimum=0.0)
        ts = float(now if now is not None else time.time())
        exec_id = f"pbx_{secrets.token_hex(8)}"

        with self._lock, self._store.transaction():
            row = self._store.fetchone(
                "SELECT playbook_id, workspace_id FROM distilled_playbooks WHERE playbook_id = ? AND workspace_id = ?",
                (playbook_id, workspace_id),
            )
            if row is None:
                raise FileNotFoundError(f"playbook {playbook_id!r} not found")
            self._store.execute(
                "INSERT INTO playbook_executions ("
                "exec_id, playbook_id, workspace_id, session_id, outcome, score, cost_usd, latency_ms, notes, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    exec_id,
                    playbook_id,
                    workspace_id,
                    session_id,
                    eff_outcome,
                    sc,
                    cost,
                    lat,
                    str(_scrub_playbook_value(str(notes or "")))[:1024],
                    ts,
                ),
            )
            if eff_outcome == "success":
                self._store.execute(
                    "UPDATE distilled_playbooks SET success_count = success_count + 1, updated_at = ? WHERE playbook_id = ?",
                    (ts, playbook_id),
                )
            elif eff_outcome == "failure":
                self._store.execute(
                    "UPDATE distilled_playbooks SET failure_count = failure_count + 1, updated_at = ? WHERE playbook_id = ?",
                    (ts, playbook_id),
                )
            exec_row = self._store.fetchone("SELECT * FROM playbook_executions WHERE exec_id = ?", (exec_id,))
            assert exec_row is not None
            return self._row_to_execution(exec_row)

    def telemetry(
        self,
        playbook_id: str,
        *,
        workspace_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any] | None:
        """Return empirical usage metrics and recent executions for a playbook."""
        pb = self.get_playbook(playbook_id, workspace_id=workspace_id)
        if pb is None:
            return None
        lim = max(1, min(int(limit), 200))
        rows = self._store.fetchall(
            "SELECT * FROM playbook_executions WHERE playbook_id = ? ORDER BY created_at DESC LIMIT ?",
            (playbook_id, lim),
        )
        agg = self._store.fetchone(
            "SELECT COUNT(*) AS total, COALESCE(AVG(score), 0.0) AS avg_score, "
            "COALESCE(AVG(cost_usd), 0.0) AS avg_cost, COALESCE(AVG(latency_ms), 0.0) AS avg_latency "
            "FROM playbook_executions WHERE playbook_id = ?",
            (playbook_id,),
        )
        succ = int(pb["success_count"])
        fail = int(pb["failure_count"])
        denom = succ + fail
        return {
            "playbook_id": playbook_id,
            "workspace_id": pb["workspace_id"],
            "status": pb["status"],
            "version": pb["version"],
            "success_count": succ,
            "failure_count": fail,
            "success_rate": round(succ / float(denom), 4) if denom > 0 else None,
            "execution_count": int(agg["total"] or 0) if agg is not None else 0,
            "avg_score": round(_finite_float(agg["avg_score"] if agg else 0.0), 4),
            "avg_cost_usd": round(_finite_float(agg["avg_cost"] if agg else 0.0), 6),
            "avg_latency_ms": round(_finite_float(agg["avg_latency"] if agg else 0.0), 2),
            "recent_executions": [self._row_to_execution(r) for r in rows],
        }


def has_initialized_playbook_store() -> bool:
    """Return True if a playbook store singleton or DB already exists (avoids cold SQLite creation)."""
    if _DEFAULT_PLAYBOOK_STORE is not None:
        return True
    if configured_relational_dialect() == "postgres":
        return True
    return PlaybookStore._default_path().exists()


def get_playbook_store() -> PlaybookStore:
    global _DEFAULT_PLAYBOOK_STORE
    with _STORE_LOCK:
        if _DEFAULT_PLAYBOOK_STORE is None:
            _DEFAULT_PLAYBOOK_STORE = PlaybookStore()
        return _DEFAULT_PLAYBOOK_STORE


def reset_playbook_store() -> None:
    global _DEFAULT_PLAYBOOK_STORE
    with _STORE_LOCK:
        _DEFAULT_PLAYBOOK_STORE = None


__all__ = [
    "PlaybookMatch",
    "PlaybookStore",
    "VALID_PLAYBOOK_OUTCOMES",
    "VALID_PLAYBOOK_STATUSES",
    "compute_text_embedding",
    "cosine_similarity",
    "get_playbook_store",
    "has_initialized_playbook_store",
    "normalize_slug",
    "render_skill_markdown",
    "reset_playbook_store",
]
