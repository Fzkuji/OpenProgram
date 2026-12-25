"""The passages that answer a query best, from one or more collections.

SQLite's FTS5 ranks the passages that hold any word of the query by BM25. The
best of each collection are then ranked together by the share of the query they
hold, the rare words counting more, so that a passage with all words comes
before one that repeats a single one. A search reads the entries of the query's
words only, whatever the collection holds.
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from dataclasses import dataclass
from functools import partial
from typing import Any

from openprogram.state.memory.retrieval.words import search_terms, tokenize

from .collections import Collection, folder_of
from .index import KnowledgeIndex

#: Words of a query that are looked up, the first ones.
MOST_TERMS = 40
#: Passages of a collection that are ranked together with those of the others.
_CANDIDATES = 80
#: A word in more than this share of a large collection's passages is looked up only when nothing rarer is asked for.
_COMMON, _LARGE = 0.3, 2000
#: Passages of one document among the results, as long as there are others.
_OF_ONE_DOCUMENT = 3


@dataclass(frozen=True)
class Hit:
    collection: Collection
    source: str
    path: str
    title: str
    place: dict[str, Any]
    heading: str
    content: str
    document: int
    number: int
    stamp: str
    score: float


def search(collections: list[Collection], query: str, limit: int = 8) -> list[Hit]:
    """The best passages, the best first. Empty when no passage holds a word of the query."""
    terms = search_terms(query)[:MOST_TERMS]
    if not terms:
        return []
    found: list[Hit] = []
    for collection in collections:
        index = KnowledgeIndex.existing(folder_of(collection.id))
        if index is not None:
            found += index.ask(partial(_best, collection=collection, terms=terms, query=query), long=True)
    found.sort(key=lambda hit: (-hit.score, hit.path, hit.number))
    return _spread(found, limit)


def _spread(hits: list[Hit], limit: int) -> list[Hit]:
    """The first ``limit`` hits, with few of the same document while others are left."""
    taken: dict[tuple[str, int], int] = {}
    first, later = [], []
    for hit in hits:
        key = hit.collection.id, hit.document
        taken[key] = taken.get(key, 0) + 1
        (first if taken[key] <= _OF_ONE_DOCUMENT else later).append(hit)
    return (first + later)[:limit]


def _best(db: sqlite3.Connection, collection: Collection, terms: list[str], query: str) -> list[Hit]:
    counts = {}
    for term in terms:
        row = db.execute("SELECT doc FROM vocabulary WHERE term=?", (term,)).fetchone()
        if row:
            counts[term] = row[0]
    if not counts:
        return []
    total = db.execute("SELECT count(*) FROM passage").fetchone()[0] or 1
    asked = [term for term in counts if total < _LARGE or counts[term] <= total * _COMMON] or [min(counts, key=counts.__getitem__)]
    rows = db.execute(
        "SELECT rowid, bm25(words, 1.0, 1.5) FROM words WHERE words MATCH ? ORDER BY 2 LIMIT ?",
        (" OR ".join('"' + term.replace('"', '""') + '"' for term in asked), _CANDIDATES)).fetchall()
    if not rows:
        return []
    strongest = max(-score for _row, score in rows) or 1.0
    # A word no passage holds counts as a rare one: an answer that lacks it is a weaker one.
    weights = {term: math.log(1 + total / counts.get(term, 1)) for term in terms}
    whole = sum(weights.values()) or 1.0
    kept = {source.id for source in collection.sources}
    phrase = _phrase(query)
    hits = []
    for number, score in rows:
        place, heading, content, at, document, source, path, title, stamp = db.execute(
            "SELECT passage.place, passage.heading, passage.content, passage.number, document.id, document.source, "
            "document.path, document.title, document.stamp FROM passage JOIN document ON document.id=passage.document "
            "WHERE passage.id=?", (number,)).fetchone()
        if source not in kept:      # taken out; the next update forgets it
            continue
        held = set(tokenize(content)) | set(tokenize(f"{title} {heading}"))
        covered = sum(weight for term, weight in weights.items() if term in held) / whole
        final = 0.65 * covered + 0.35 * (-score / strongest) + (0.15 if phrase and phrase.search(content) else 0.0)
        hits.append(Hit(collection, source, path, title, json.loads(place), heading, content, document, at, stamp,
                        round(final, 4)))
    return hits


def _phrase(query: str) -> re.Pattern[str] | None:
    """The whole query as it is typed, whatever stands between its words."""
    words = re.findall(r"\w+", query)
    return re.compile(r"[\W_]*".join(map(re.escape, words)), re.IGNORECASE) if 1 < len("".join(words)) <= 200 else None


def file_state(hit_path: str, stamp: str) -> str:
    """Whether the file of a hit is still the one that was read: ``same``, ``changed`` or ``gone``."""
    try:
        info = os.stat(hit_path)
    except OSError:
        return "gone"
    return "same" if stamp_of(info) == stamp else "changed"


def stamp_of(info: os.stat_result) -> str:
    return f"{info.st_mtime_ns}:{info.st_size}"


__all__ = ["Hit", "MOST_TERMS", "file_state", "search", "stamp_of"]
