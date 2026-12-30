"""Read-only event-level embedding retrieval over the memory workspace.

The events come from the same index as the keyword search. The vector of a
paragraph is kept in memory and on disk by its text, so only new and changed
paragraphs are encoded.
"""

from __future__ import annotations

from array import array
import hashlib
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from ..workspace_layout import runtime_dir
from .bm25 import MemoryBM25Index, limits, source_line
from .embedding_model import configured_model_id, load_encoder
from .events import MemoryEvent, path_prefix_of, time_window
from .index import EVENT, TopicIndex, event_of

_log = logging.getLogger(__name__)
#: Paragraphs encoded at once: between two batches a turn that waits can go on.
_BATCH = 64
#: Seconds the thread that encodes the rest keeps the lock: a search waits for no more than that and a batch.
_HOLD = 0.25
#: Vectors kept on disk of paragraphs that are gone, before they are deleted: this many, or as many as are in use.
_SPARE = 1_000

_default_encoder: Any | None = None
_default_encoder_model: str = ""
_default_encoder_lock = threading.RLock()


def load_default_encoder(*, local_files_only: bool = True) -> Any:
    """Load the active local encoder once without downloading runtime assets."""
    global _default_encoder, _default_encoder_model
    configured = configured_model_id()
    if _default_encoder is None or _default_encoder_model != configured:
        with _default_encoder_lock:
            if _default_encoder is None or _default_encoder_model != configured:
                if configured:
                    _default_encoder = load_encoder(
                        local_files_only=local_files_only, model=configured,
                    )
                else:
                    _default_encoder = load_encoder(local_files_only=local_files_only)
                _default_encoder_model = configured
    return _default_encoder


def forget_default_encoder() -> None:
    """Drop the loaded encoder: its files were removed, or a new copy was installed."""
    global _default_encoder, _default_encoder_model
    with _default_encoder_lock:
        _default_encoder = None
        _default_encoder_model = ""


def default_model_is_available() -> bool:
    try:
        load_default_encoder(local_files_only=True)
    except Exception:
        return False
    return True


class _DiskEmbeddingCache:
    """The vectors of paragraphs as float32, by model and text, in SQLite or PostgreSQL."""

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

    def keep_only(self, keys: list[str]) -> None:
        """Delete what no paragraph has any more, once it is more than what is in use."""
        if self._is_postgres():
            return      # one table for every workspace: these keys say nothing about the others
        try:
            conn = self._connect()
            try:
                with conn:
                    held = conn.execute("SELECT count(*) FROM embeddings").fetchone()[0]
                    if held <= 2 * len(keys) + _SPARE:
                        return
                    conn.execute("CREATE TEMP TABLE used(cache_key TEXT PRIMARY KEY)")
                    conn.executemany("INSERT OR IGNORE INTO used VALUES(?)", [(key,) for key in keys])
                    conn.execute("DELETE FROM embeddings WHERE cache_key NOT IN (SELECT cache_key FROM used)")
            finally:
                conn.close()
        except Exception as exc:
            _log.debug("disk embedding cache not trimmed: %s", exc)


class MemoryEmbeddingIndex:
    """The vectors of one memory workspace; they follow the Topic files."""

    def __init__(
        self,
        memory_dir: str | Path,
        *,
        encoder: Any | None = None,
        enable_disk_cache: bool = True,
        cache_path: str | Path | None = None,
    ):
        self.memory_dir = Path(memory_dir).resolve()
        self._lexical = MemoryBM25Index(self.memory_dir)
        self._explicit_encoder = encoder
        self._cache = _DiskEmbeddingCache(
            Path(cache_path) if cache_path else runtime_dir(self.memory_dir) / "embeddings.sqlite",
        ) if enable_disk_cache else None
        self._lock = threading.RLock()
        self._in_background: threading.Thread | None = None
        # The events that have a vector, in the order of the rows of ``_vectors``, each of length one.
        self._numbers: list[int] = []
        self._keys: list[str] = []
        self._vectors: Any | None = None
        self._width: int | None = None
        #: The index, its revision, and the encoder model these were made from.
        self._made_from: tuple[Any, Any, str] | None = None

    @property
    def encoder(self) -> Any:
        if self._explicit_encoder is not None:
            return self._explicit_encoder
        return load_default_encoder(local_files_only=True)

    @staticmethod
    def _search_text(event: MemoryEvent) -> str:
        headings = " ".join(event.headings)
        return f"{event.content} {event.path} {headings} {event.date}"

    @staticmethod
    def _model_of(encoder: Any) -> str:
        return str(
            getattr(encoder, "model_name", None)
            or getattr(encoder, "model_id", None)
            or getattr(type(encoder), "__name__", "default")
        )

    @property
    def _model(self) -> str:
        return self._model_of(self.encoder)

    def _key(self, text: str, *, model: str | None = None) -> str:
        active_model = self._model if model is None else model
        return hashlib.sha256(f"{active_model}\0{text}".encode("utf-8")).hexdigest()

    # -- keeping the vectors ---------------------------------------------------

    def _follow(
        self,
        index: TopicIndex,
        until: float | None,
        *,
        encoder: Any | None = None,
    ) -> bool:
        """Have a vector for every event. Whether that was done before ``until``."""
        import numpy as np

        with self._lock:
            active_encoder = self.encoder if encoder is None else encoder
            model = self._model_of(active_encoder)
            made, changed = index.state("made"), index.state("changed")
            if self._made_from == (made, changed, model):
                return True
            numbers = index.ask(lambda db: [number for number, in db.execute("SELECT id FROM event ORDER BY id")])
            if self._made_from is None or self._made_from[0] != made or self._made_from[2] != model:
                # Different index file or switched embedding model: drop stale RAM vectors.
                self._numbers, self._keys, self._vectors, self._width = [], [], None, None
            self._made_from = (made, None, model)
            self._forget(set(numbers))
            have = set(self._numbers)
            missing = [number for number in numbers if number not in have]
            parts = [] if self._vectors is None else [self._vectors]
            late = False
            for at in range(0, len(missing), _BATCH):
                late = until is not None and at > 0 and time.monotonic() > until
                if late:
                    break
                part = self._vectors_of(
                    index, missing[at:at + _BATCH],
                    encoder=active_encoder, model=model,
                )
                if part is None:
                    continue
                if parts and part.shape[1] != parts[0].shape[1]:
                    # The vectors on disk are of an encoder with the same name and another width: all again.
                    self._made_from, self._numbers, self._keys, self._vectors, self._width = None, [], [], None, None
                    return self._follow(index, until, encoder=active_encoder)
                parts.append(part)
            if parts:
                self._vectors = np.concatenate(parts) if len(parts) > 1 else parts[0]
            if late:
                return False
            if missing and self._cache is not None:
                self._cache.keep_only(self._keys)
            self._made_from = (made, changed, model)
            return True

    def _forget(self, numbers: set[int]) -> None:
        kept = [at for at, number in enumerate(self._numbers) if number in numbers]
        if self._vectors is not None and len(kept) < len(self._numbers):
            self._vectors = self._vectors[kept]
            self._numbers = [self._numbers[at] for at in kept]
            self._keys = [self._keys[at] for at in kept]

    def _vectors_of(
        self,
        index: TopicIndex,
        numbers: list[int],
        *,
        encoder: Any | None = None,
        model: str | None = None,
    ) -> Any | None:
        """The vectors of these events, each of length one, and note whose they are."""
        import numpy as np

        active_encoder = self.encoder if encoder is None else encoder
        active_model = self._model_of(active_encoder) if model is None else model

        def look(db: sqlite3.Connection) -> list[tuple[int, str]]:
            return [(row[0], self._search_text(event_of(row[1:]))) for row in db.execute(
                f"SELECT id, {EVENT} FROM event WHERE id IN ({','.join('?' * len(numbers))})", numbers)]
        rows = index.ask(look)
        if not rows:
            return None
        keys = [self._key(text, model=active_model) for _, text in rows]
        vectors = self._encoded(
            keys, [text for _, text in rows],
            encoder=active_encoder, model=active_model,
        )
        lengths = np.linalg.norm(vectors, axis=1, keepdims=True)
        self._numbers += [number for number, _ in rows]
        self._keys += keys
        return np.divide(vectors, lengths, out=np.zeros_like(vectors), where=lengths != 0)

    def _encoded(
        self,
        keys: list[str],
        texts: list[str],
        *,
        encoder: Any | None = None,
        model: str | None = None,
    ) -> Any:
        """The vectors of these texts, from the disk where it has them."""
        import numpy as np

        active_encoder = self.encoder if encoder is None else encoder
        active_model = self._model_of(active_encoder) if model is None else model

        def encode(places: list[int]) -> None:
            batch_texts = [texts[at] for at in places]
            encode_fn = getattr(active_encoder, "encode_passages", active_encoder.encode)
            made = np.asarray(encode_fn(batch_texts), dtype="<f4")
            self._width = made.shape[1]
            found.update({keys[at]: made[row] for row, at in enumerate(places)})

        found = {key: np.frombuffer(blob, dtype="<f4") for key, blob in
                 (self._cache.get_many(keys) if self._cache is not None else {}).items() if blob and len(blob) % 4 == 0}
        missing = [at for at, key in enumerate(keys) if key not in found]
        if missing:
            encode(missing)
        width = self._width or len(found[keys[0]])
        other = [at for at, key in enumerate(keys) if len(found[key]) != width]
        if other:
            encode(other)
        written = {keys[at]: found[keys[at]] for at in missing + other}
        if self._cache is not None:
            self._cache.put_many([(key, active_model, len(vector), array("f", vector.tolist()).tobytes())
                                  for key, vector in written.items()])
        return np.stack([found[key] for key in keys])

    def _go_on(self, index: TopicIndex) -> None:
        def finish() -> None:
            try:
                while not self._follow(index, time.monotonic() + _HOLD):
                    time.sleep(0.01)    # else this thread takes the lock again before the one that waits for it
            except Exception:  # noqa: BLE001 - the next search encodes what is missing
                _log.warning("the vectors of %s are not complete", self.memory_dir, exc_info=True)
        if self._in_background is None or not self._in_background.is_alive():
            self._in_background = threading.Thread(target=finish, daemon=True, name="memory-vectors")
            self._in_background.start()

    # -- searching -------------------------------------------------------------

    def search(
        self,
        query: str,
        *,
        top_k: int = 10,
        date_from: str | None = None,
        date_to: str | None = None,
        path_prefix: str | None = None,
        min_similarity: float = 0.25,
        wait: float | None = None,
    ) -> list[dict[str, Any]]:
        """The events closest in meaning to ``query``.

        ``wait`` limits how long new paragraphs are read and encoded first; the
        others are then found by a later search.
        """
        query = str(query).strip()
        window = time_window(date_from, date_to)
        until = None if wait is None else time.monotonic() + wait
        self._lexical.refresh(wait)
        index = self._lexical.index
        if not query or index is None:
            return []

        active_encoder = self.encoder  # Loaded first: where the packages are missing it says which.
        import numpy as np

        with self._lock:
            done = self._follow(index, until, encoder=active_encoder)
            numbers, vectors = list(self._numbers), self._vectors
        query_encode_fn = getattr(active_encoder, "encode_queries", active_encoder.encode)
        asked = np.asarray(query_encode_fn([query]), dtype="<f4")[0]
        if not done:
            self._go_on(index)
        if vectors is None:
            return []
        length = float(np.linalg.norm(asked))
        similar = vectors @ (asked / length) if length else np.zeros(len(numbers), dtype="<f4")
        where, values = limits(path_prefix_of(path_prefix) if path_prefix else "", window)
        if where:
            allowed = index.ask(lambda db: {number for number, in db.execute(f"SELECT id FROM event WHERE {where}", values)})
            similar = np.where([number in allowed for number in numbers], similar, -1.0)
        count = max(1, min(int(top_k), 50))
        enough = [at for at in np.flatnonzero(similar >= min_similarity).tolist()]
        # Equal ones are ordered by their place, so every event as close as the last one shown is read.
        least = sorted((float(similar[at]) for at in enough), reverse=True)[:count][-1:]
        chosen = {numbers[at]: float(similar[at]) for at in enough if float(similar[at]) >= least[0]}
        rows = index.ask(lambda db: [(similarity, event_of(row)) for number, similarity in chosen.items()
                                     for row in db.execute(f"SELECT {EVENT} FROM event WHERE id=?", (number,))])
        rows.sort(key=lambda row: (-row[0], row[1].path, row[1].line, row[1].event_id))
        return [{
            "event": event.event_id, "path": event.path, "line": event.line, "date": event.date,
            "content": event.content, "refs": event.refs, "origin": event.origin, "similarity": similarity,
        } for similarity, event in rows[:count]]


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
