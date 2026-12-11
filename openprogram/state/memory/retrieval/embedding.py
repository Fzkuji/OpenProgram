"""Read-only event-level embedding retrieval over the memory workspace."""

from __future__ import annotations

from array import array
import hashlib
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .bm25 import (
    _DATE_RE,
    MemoryEvent,
    _event_overlaps_window,
    _indexable_files,
    _query_time_window,
    _normalize_path_prefix,
    event_matches_path_prefix,
    recency_boost,
    source_line,
    topic_events,
)
from ..workspace_layout import runtime_dir

_log = logging.getLogger(__name__)
from .embedding_model import load_encoder
_default_encoder: Any | None = None
_default_encoder_lock = threading.RLock()


def load_default_encoder(*, local_files_only: bool = True) -> Any:
    """Load the fixed encoder once without downloading runtime assets."""
    global _default_encoder
    if _default_encoder is None:
        with _default_encoder_lock:
            if _default_encoder is None:
                _default_encoder = load_encoder(local_files_only=local_files_only)
    return _default_encoder


def forget_default_encoder() -> None:
    """Drop the loaded encoder: its files were removed, or a new copy was installed."""
    global _default_encoder
    with _default_encoder_lock:
        _default_encoder = None


def default_model_is_available() -> bool:
    try:
        load_default_encoder(local_files_only=True)
    except Exception:
        return False
    return True


def _cache_key(model_id: str, text: str, file_sig: str = "") -> str:
    return hashlib.sha256(f"{model_id}\0{file_sig}\0{text}".encode("utf-8")).hexdigest()


def _file_sig(memory_dir: Path, rel_path: str) -> str:
    if not rel_path:
        return ""
    try:
        st = (memory_dir / rel_path).stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return ""


class _DiskEmbeddingCache:
    """Content-addressed dual-dialect (SQLite WAL / PostgreSQL) cache storing float32 embeddings."""

    _SCHEMA = """
        CREATE TABLE IF NOT EXISTS embeddings (
            cache_key TEXT PRIMARY KEY,
            model_id TEXT NOT NULL,
            dim INTEGER NOT NULL,
            vec BLOB NOT NULL,
            updated_at REAL NOT NULL
        )
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    @staticmethod
    def _is_postgres() -> bool:
        from openprogram.state.relational import configured_relational_dialect

        return configured_relational_dialect() == "postgres"

    def _connect(self) -> Any:
        if self._is_postgres():
            from openprogram.state.relational import open_relational_store

            rel = open_relational_store("memory_embeddings", self.db_path)
            rel.execute(self._SCHEMA)
            try:
                ext = rel.fetchone("SELECT 1 FROM pg_extension WHERE extname = 'vector' LIMIT 1")
                if ext is not None:
                    rel.execute("ALTER TABLE embeddings ADD COLUMN IF NOT EXISTS vec_pg vector")
            except Exception as exc:
                _log.debug("pgvector schema init skipped: %s", exc)
            return rel
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(self._SCHEMA)
        return conn

    def get_many(self, keys: list[str]) -> dict[str, bytes]:
        is_pg = self._is_postgres()
        if not keys or (not is_pg and not self.db_path.exists()):
            return {}
        found: dict[str, bytes] = {}
        try:
            conn = self._connect()
            try:
                for start in range(0, len(keys), 500):
                    chunk = keys[start : start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT cache_key, vec FROM embeddings WHERE cache_key IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    for row in rows:
                        k, blob = row[0], row[1]
                        found[str(k)] = bytes(blob)
            finally:
                conn.close()
        except Exception as exc:
            _log.debug("disk embedding cache lookup skipped: %s", exc)
        return found

    def put_many(self, entries: list[tuple[str, str, int, bytes]]) -> None:
        if not entries:
            return
        now = time.time()
        upsert_sql = """
            INSERT INTO embeddings (cache_key, model_id, dim, vec, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                model_id = excluded.model_id,
                dim = excluded.dim,
                vec = excluded.vec,
                updated_at = excluded.updated_at
        """
        try:
            conn = self._connect()
            try:
                if self._is_postgres():
                    conn.executemany(
                        upsert_sql,
                        [(k, model_id, dim, bytes(blob), now) for k, model_id, dim, blob in entries],
                    )
                    try:
                        import numpy as np

                        ext = conn.fetchone("SELECT 1 FROM pg_extension WHERE extname = 'vector' LIMIT 1")
                        if ext is not None:
                            for k, _mid, d_i, blob in entries:
                                if int(d_i) <= 0:
                                    continue
                                arr = np.frombuffer(bytes(blob), dtype="<f4")
                                vec_lit = "[" + ",".join(f"{float(v):.6f}" for v in arr.tolist()) + "]"
                                conn.execute(
                                    "UPDATE embeddings SET vec_pg = ?::vector WHERE cache_key = ?",
                                    (vec_lit, k),
                                )
                    except Exception as exc:
                        _log.debug("pgvector vec_pg populate skipped: %s", exc)
                else:
                    with conn:
                        conn.executemany(
                            upsert_sql,
                            [(k, model_id, dim, blob, now) for k, model_id, dim, blob in entries],
                        )
            finally:
                conn.close()
        except Exception as exc:
            _log.debug("disk embedding cache write skipped: %s", exc)


class MemoryEmbeddingIndex:
    """Rebuild an embedding index from Topic files with content-addressed disk caching."""

    def __init__(
        self,
        memory_dir: str | Path,
        *,
        encoder: Any | None = None,
        files: list[Path] | tuple[Path, ...] | None = None,
        enable_disk_cache: bool = True,
        cache_path: str | Path | None = None,
        recency_half_life_days: float | None = None,
    ):
        self.memory_dir = Path(memory_dir).resolve()
        self.topics_dir = self.memory_dir / "topics"
        self._visible_files = None if files is None else tuple(files)
        self._encoder = encoder
        self._enable_disk_cache = bool(enable_disk_cache)
        self._cache_path = (
            Path(cache_path)
            if cache_path
            else (runtime_dir(self.memory_dir) / "embeddings.sqlite")
        )
        self._recency_half_life_days = recency_half_life_days
        self._events_cache: list[MemoryEvent] | None = None
        self._document_vectors: Any | None = None
        self._lock = threading.RLock()

    @property
    def encoder(self) -> Any:
        if self._encoder is None:
            with self._lock:
                if self._encoder is None:
                    self._encoder = load_default_encoder(local_files_only=True)
        return self._encoder

    def _events(self) -> list[MemoryEvent]:
        if self._events_cache is not None:
            return self._events_cache
        with self._lock:
            if self._events_cache is not None:
                return self._events_cache
            self._events_cache = topic_events(
                self.memory_dir,
                _indexable_files(self.memory_dir, self._visible_files),
            )
        return self._events_cache

    @staticmethod
    def _search_text(event: MemoryEvent) -> str:
        headings = " ".join(event.headings)
        return f"{event.content} {event.path} {headings} {event.date}"

    def _model_id(self) -> str:
        enc = self.encoder
        return str(
            getattr(enc, "model_name", None)
            or getattr(enc, "model_id", None)
            or getattr(type(enc), "__name__", "default")
        )

    def _encode_with_cache(self, events: list[MemoryEvent], documents: list[str]):
        import numpy as np

        if not self._enable_disk_cache:
            return np.asarray(self.encoder.encode(documents), dtype=float)

        cache = _DiskEmbeddingCache(self._cache_path)
        model_id = self._model_id()
        keys = [
            _cache_key(model_id, doc, _file_sig(self.memory_dir, event.path))
            for event, doc in zip(events, documents)
        ]
        cached_blobs = cache.get_many(keys)

        vectors: list[list[float] | None] = [None] * len(documents)
        miss_indices: list[int] = []
        expected_dim: int | None = None
        for idx, key in enumerate(keys):
            blob = cached_blobs.get(key)
            if blob is None or len(blob) % 4 != 0 or not blob:
                miss_indices.append(idx)
                continue
            arr = array("f")
            arr.frombytes(blob)
            dim = len(arr)
            if expected_dim is None:
                expected_dim = dim
            elif dim != expected_dim:
                miss_indices.append(idx)
                continue
            vectors[idx] = list(arr)

        if miss_indices:
            miss_docs = [documents[idx] for idx in miss_indices]
            encoded = np.asarray(self.encoder.encode(miss_docs), dtype=float)
            enc_dim = int(encoded.shape[1]) if encoded.ndim == 2 and encoded.shape[0] > 0 else None
            if enc_dim is not None and expected_dim is not None and enc_dim != expected_dim:
                # Re-encode everything cleanly if cached dimensions differ from live encoder.
                encoded_all = np.asarray(self.encoder.encode(documents), dtype=float)
                all_rows = [
                    (
                        keys[i],
                        model_id,
                        len(encoded_all[i]),
                        array("f", [float(x) for x in encoded_all[i]]).tobytes(),
                    )
                    for i in range(len(documents))
                ]
                cache.put_many(all_rows)
                return encoded_all
            to_store: list[tuple[str, str, int, bytes]] = []
            for local_i, doc_idx in enumerate(miss_indices):
                row_vals = [float(x) for x in encoded[local_i]]
                vectors[doc_idx] = row_vals
                arr = array("f", row_vals)
                to_store.append((keys[doc_idx], model_id, len(row_vals), arr.tobytes()))
            cache.put_many(to_store)

        return np.asarray(vectors, dtype=float)

    def search(
        self,
        query: str,
        *,
        top_k: int = 10,
        date_from: str | None = None,
        date_to: str | None = None,
        path_prefix: str | None = None,
        min_similarity: float = 0.25,
        recency_half_life_days: float | None = None,
    ) -> list[dict[str, Any]]:
        query = str(query).strip()
        events = self._events()
        if not query or not events:
            return []

        import numpy as np

        if self._document_vectors is None:
            with self._lock:
                if self._document_vectors is None:
                    documents = [self._search_text(event) for event in events]
                    self._document_vectors = self._encode_with_cache(events, documents)
        time_window = _query_time_window(date_from, date_to)
        candidate_indices = [
            index
            for index, event in enumerate(events)
            if _event_overlaps_window(event, time_window)
            and (
                not path_prefix
                or event_matches_path_prefix(
                    event.path, _normalize_path_prefix(path_prefix),
                )
            )
        ]
        if not candidate_indices:
            return []
        candidate_events = [events[index] for index in candidate_indices]
        with self._lock:
            query_vector = np.asarray(
                self.encoder.encode([query]), dtype=float
            )[0]
        similarities: Any = None
        if len(candidate_events) > 128 and _DiskEmbeddingCache._is_postgres():
            similarities = self._try_pgvector_similarities(query_vector, candidate_events)
        if similarities is None:
            document_vectors = self._document_vectors[candidate_indices]
            document_norms = np.linalg.norm(document_vectors, axis=1)
            query_norm = np.linalg.norm(query_vector)
            query_norm = np.linalg.norm(query_vector)
            denominators = document_norms * query_norm
            similarities = np.divide(
                document_vectors @ query_vector,
                denominators,
                out=np.zeros(len(candidate_events), dtype=float),
                where=denominators != 0,
            )

        half_life = (
            recency_half_life_days
            if recency_half_life_days is not None
            else self._recency_half_life_days
        )
        results = []
        for event, similarity in zip(candidate_events, similarities):
            sim = float(similarity)
            if sim < min_similarity:
                continue
            if half_life is not None and half_life > 0:
                eff_date = event.date
                if not eff_date:
                    m = _DATE_RE.search(event.content) or _DATE_RE.search(" ".join(event.headings))
                    eff_date = m.group(0) if m else ""
                sim += recency_boost(eff_date, half_life_days=float(half_life), max_bonus=0.08)
            results.append(
                {
                    "event": event.event_id,
                    "path": event.path,
                    "line": event.line,
                    "date": event.date,
                    "content": event.content,
                    "refs": event.refs,
                    "origin": event.origin,
                    "similarity": sim,
                }
            )
        results.sort(
            key=lambda row: (
                -row["similarity"], row["path"], row["line"], row["event"]
            )
        )
        return results[: max(1, min(int(top_k), 50))]

    def _try_pgvector_similarities(self, query_vector: Any, candidate_events: list[MemoryEvent]) -> list[float] | None:
        """Probe optional Postgres ``pgvector`` HNSW cosine similarities with safe fallback."""
        rel = None
        try:
            from openprogram.state.relational import open_relational_store

            rel = open_relational_store("memory_embeddings", self._cache_path)
            ext = rel.fetchone("SELECT 1 FROM pg_extension WHERE extname = 'vector' LIMIT 1")
            col = rel.fetchone(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'embeddings' AND column_name = 'vec_pg' LIMIT 1"
            )
            if ext is None or col is None:
                return None
            q_list = query_vector.tolist() if hasattr(query_vector, "tolist") else list(query_vector)
            vec_lit = "[" + ",".join(f"{float(v):.6f}" for v in q_list) + "]"
            model_id = self._model_id()
            keys = [
                _cache_key(model_id, self._search_text(ev), _file_sig(self.memory_dir, ev.path))
                for ev in candidate_events
            ]
            score_map: dict[str, float] = {}
            for start in range(0, len(keys), 500):
                chunk = keys[start : start + 500]
                marks = ",".join("?" for _ in chunk)
                rows = rel.fetchall(
                    f"SELECT cache_key, 1.0 - (vec_pg <=> ?::vector) AS cos_sim "
                    f"FROM embeddings WHERE cache_key IN ({marks}) AND vec_pg IS NOT NULL",
                    (vec_lit, *chunk),
                )
                for r in rows:
                    score_map[str(r["cache_key"])] = float(r["cos_sim"] or 0.0)
            if len(score_map) < len(candidate_events):
                return None
            return [score_map.get(k, 0.0) for k in keys]
        except Exception:
            return None
        finally:
            if rel is not None:
                try:
                    rel.close()
                except Exception as exc:
                    _log.debug("relational store close skipped: %s", exc)


def render_search_results(results: list[dict[str, Any]]) -> str:
    if not results:
        return "No embedding matches."
    return "\n".join(
        f"{rank}. {row['path']}:{row['line']} "
        f"[date={row['date'] or 'unknown'}; "
        f"similarity={row['similarity']:.4f}]\n"
        f"   {row['content']}\n"
        + source_line(row)
        for rank, row in enumerate(results, start=1)
    )
