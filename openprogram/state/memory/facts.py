"""Citation-backed structured MemoryFactStore with contradiction/supersession tracking."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterable, Sequence
import uuid

from openprogram.state.relational import configured_relational_dialect, open_relational_store

from .markdown.parser import read_topic_text

_CITE_RE = re.compile(r"\[cite:([^:\]\s]+):([^\]\s]+)\]")
_KV_LINE_RE = re.compile(r"^\s*[-*]\s+([^:\n]{1,64}):\s+(.+?)\s*$")
_BULLET_LINE_RE = re.compile(r"^\s*[-*]\s+(.+?)\s*$")


@dataclass(frozen=True)
class FactCitation:
    session_id: str
    msg_id: str
    ts: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"session_id": self.session_id, "msg_id": self.msg_id, "ts": self.ts}


@dataclass(frozen=True)
class MemoryFact:
    fact_id: str
    topic: str
    subject_key: str
    claim: str
    citations: tuple[FactCitation, ...]
    confidence: float
    status: str
    superseded_by: str | None
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "fact_id": self.fact_id,
            "topic": self.topic,
            "subject_key": self.subject_key,
            "claim": self.claim,
            "citations": [c.to_dict() for c in self.citations],
            "confidence": self.confidence,
            "status": self.status,
            "superseded_by": self.superseded_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _norm_claim(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def _normalize_citations(citations: Sequence[FactCitation | dict[str, Any]]) -> tuple[FactCitation, ...]:
    seen: dict[tuple[str, str], FactCitation] = {}
    for c in citations:
        if isinstance(c, FactCitation):
            item = c
        elif isinstance(c, dict):
            item = FactCitation(
                session_id=str(c.get("session_id") or "").strip(),
                msg_id=str(c.get("msg_id") or "").strip(),
                ts=float(c.get("ts") or 0.0),
            )
        else:
            continue
        if not item.session_id and not item.msg_id:
            continue
        k = (item.session_id, item.msg_id)
        prev = seen.get(k)
        if prev is None or item.ts > prev.ts:
            seen[k] = item
    return tuple(sorted(seen.values(), key=lambda x: (x.session_id, x.msg_id, x.ts)))


class MemoryFactStore:
    """Dual-dialect (WAL SQLite / PostgreSQL) store for atomic claims with provenance citations."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._dialect = configured_relational_dialect()
        self._lock = threading.Lock()
        self._rel: Any = None
        schema_sql = """
            CREATE TABLE IF NOT EXISTS memory_facts (
                fact_id TEXT PRIMARY KEY,
                topic TEXT NOT NULL,
                subject_key TEXT NOT NULL,
                claim TEXT NOT NULL,
                claim_norm TEXT NOT NULL,
                citations_json TEXT NOT NULL,
                confidence REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                superseded_by TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_facts_topic_subj_status
                ON memory_facts(topic, subject_key, status);
        """
        if self._dialect == "postgres":
            self._rel = open_relational_store("memory_facts", self.db_path)
            self._conn = self._rel
            with self._lock:
                self._rel.executescript(schema_sql)
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            with self._lock:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
                self._conn.execute("PRAGMA busy_timeout=5000")
                self._conn.executescript(schema_sql)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_fact(row: Any) -> MemoryFact:
        try:
            raw_cites = json.loads(str(row["citations_json"] or "[]"))
        except ValueError:
            raw_cites = []
        return MemoryFact(
            fact_id=str(row["fact_id"]),
            topic=str(row["topic"]),
            subject_key=str(row["subject_key"]),
            claim=str(row["claim"]),
            citations=_normalize_citations(raw_cites),
            confidence=float(row["confidence"]),
            status=str(row["status"]),
            superseded_by=row["superseded_by"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def upsert_fact(
        self,
        topic: str,
        claim: str,
        *,
        subject_key: str | None = None,
        citations: Sequence[FactCitation | dict[str, Any]] = (),
        confidence: float = 0.8,
    ) -> MemoryFact:
        cleaned_topic = str(topic or "").strip() or "general"
        cleaned_claim = str(claim or "").strip()
        if not cleaned_claim:
            raise ValueError("claim must be non-empty")
        cnorm = _norm_claim(cleaned_claim)
        skey = str(subject_key).strip().lower() if subject_key and str(subject_key).strip() else (
            "fact_" + hashlib.sha256(cnorm.encode("utf-8")).hexdigest()[:12]
        )
        cites = _normalize_citations(citations)
        conf = max(0.0, min(1.0, float(confidence)))
        now = time.time()

        def _upsert_tx() -> MemoryFact:
            active_rows = self._conn.execute(
                """
                SELECT * FROM memory_facts
                 WHERE topic = ? AND subject_key = ? AND status = 'active'
                 ORDER BY updated_at DESC
                """,
                (cleaned_topic, skey),
            ).fetchall()
            for r in active_rows:
                if str(r["claim_norm"]) == cnorm:
                    old_fact = self._row_to_fact(r)
                    merged_cites = _normalize_citations([*old_fact.citations, *cites])
                    merged_conf = max(old_fact.confidence, conf)
                    self._conn.execute(
                        """
                        UPDATE memory_facts
                           SET citations_json = ?, confidence = ?, updated_at = ?
                         WHERE fact_id = ?
                        """,
                        (
                            json.dumps([asdict(c) for c in merged_cites], ensure_ascii=False),
                            merged_conf,
                            now,
                            old_fact.fact_id,
                        ),
                    )
                    updated_row = self._conn.execute(
                        "SELECT * FROM memory_facts WHERE fact_id = ?", (old_fact.fact_id,)
                    ).fetchone()
                    assert updated_row is not None
                    return self._row_to_fact(updated_row)

            new_id = f"fact_{uuid.uuid4().hex[:12]}"
            for r in active_rows:
                self._conn.execute(
                    """
                    UPDATE memory_facts
                       SET status = 'superseded', superseded_by = ?, updated_at = ?
                     WHERE fact_id = ?
                    """,
                    (new_id, now, str(r["fact_id"])),
                )
            self._conn.execute(
                """
                INSERT INTO memory_facts (
                    fact_id, topic, subject_key, claim, claim_norm,
                    citations_json, confidence, status, superseded_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', NULL, ?, ?)
                """,
                (
                    new_id,
                    cleaned_topic,
                    skey,
                    cleaned_claim,
                    cnorm,
                    json.dumps([asdict(c) for c in cites], ensure_ascii=False),
                    conf,
                    now,
                    now,
                ),
            )
            created_row = self._conn.execute(
                "SELECT * FROM memory_facts WHERE fact_id = ?", (new_id,)
            ).fetchone()
            assert created_row is not None
            return self._row_to_fact(created_row)

        with self._lock:
            if self._rel is not None:
                with self._rel.transaction():
                    return _upsert_tx()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                res = _upsert_tx()
                self._conn.execute("COMMIT")
                return res
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_fact(self, fact_id: str) -> MemoryFact | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM memory_facts WHERE fact_id = ?", (fact_id,)).fetchone()
        return self._row_to_fact(row) if row is not None else None

    def query_facts(
        self,
        *,
        topic: str | None = None,
        subject_key: str | None = None,
        session_id: str | None = None,
        active_only: bool = True,
        min_confidence: float = 0.0,
        limit: int = 50,
    ) -> list[MemoryFact]:
        clauses: list[str] = ["confidence >= ?"]
        params: list[Any] = [float(min_confidence)]
        if active_only:
            clauses.append("status = 'active'")
        if topic is not None:
            clauses.append("topic = ?")
            params.append(str(topic).strip())
        if subject_key is not None:
            clauses.append("subject_key = ?")
            params.append(str(subject_key).strip().lower())
        where = f"WHERE {' AND '.join(clauses)}"
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM memory_facts {where} ORDER BY updated_at DESC LIMIT ?",
                (*params, max(1, min(int(limit), 500) if session_id is None else 1000)),
            ).fetchall()
        facts = [self._row_to_fact(r) for r in rows]
        if session_id is not None:
            sid = str(session_id).strip()
            facts = [f for f in facts if any(c.session_id == sid for c in f.citations)]
        return facts[: max(1, int(limit))]

    def consolidate_topic_file(
        self,
        topic_path: Path | str,
        *,
        topic: str | None = None,
        default_session_id: str = "organize",
    ) -> int:
        p = Path(topic_path)
        if not p.is_file():
            return 0
        eff_topic = str(topic or p.stem or "general").strip()
        try:
            text = read_topic_text(p, lossy=True)
        except OSError:
            return 0
        upserted = 0
        now = time.time()
        for idx, line in enumerate(text.splitlines(), start=1):
            m_kv = _KV_LINE_RE.match(line)
            if m_kv:
                skey = m_kv.group(1).strip().lower()
                raw_claim = m_kv.group(2).strip()
            else:
                m_b = _BULLET_LINE_RE.match(line)
                if not m_b:
                    continue
                skey = None
                raw_claim = m_b.group(1).strip()
            cites = [
                FactCitation(session_id=cm.group(1), msg_id=cm.group(2), ts=now)
                for cm in _CITE_RE.finditer(raw_claim)
            ]
            clean_claim = _CITE_RE.sub("", raw_claim).strip()
            if not clean_claim or len(clean_claim) < 3:
                continue
            if not cites:
                cites = [FactCitation(session_id=default_session_id, msg_id=f"{eff_topic}:L{idx}", ts=now)]
            self.upsert_fact(
                eff_topic,
                clean_claim,
                subject_key=skey,
                citations=cites,
                confidence=0.8,
            )
            upserted += 1
        return upserted


def consolidate_facts_for_topics(memory_root: Path | str, topic_relpaths: Iterable[str]) -> int:
    root = Path(memory_root)
    store = MemoryFactStore(root / "facts.db")
    total = 0
    try:
        for rel in topic_relpaths:
            p = (root / rel) if not Path(rel).is_absolute() else Path(rel)
            if p.suffix.lower() == ".md" and p.is_file():
                total += store.consolidate_topic_file(p)
    finally:
        store.close()
    return total


__all__ = [
    "FactCitation",
    "MemoryFact",
    "MemoryFactStore",
    "consolidate_facts_for_topics",
]
