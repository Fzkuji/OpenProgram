"""Keyword ranking of the memory's paragraphs, by BM25+.

It uses no embedding model and no vector store. The words come from
:mod:`.words`, the paragraphs and their entries from :mod:`.index`; this module
scores them. A search reads only the entries of the words of the message: of
``MOST_TERMS`` words at most, and about ``MOST_ENTRIES`` entries, however large
the memory or the message.
"""

from __future__ import annotations

import contextlib
import math
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any

from ..workspace_layout import runtime_dir
from .events import MemoryEvent, path_prefix_of, time_window
from .index import EVENT, TopicIndex, event_of, has_topics, place_words
from .words import content_terms, search_terms, tokenize

_DATE_RE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
#: The words of a message that are looked up. Of a longer one the first and the
#: last count: a request stands before or after what was pasted.
MOST_TERMS = 64
_LAST_TERMS = 16
#: Places in the texts that one search reads, the rarest words first: about 50 ms. A word beyond that stands in so many
#: paragraphs that it hardly tells them apart, and counts only for the share of the message a result holds.
MOST_ENTRIES = 30_000
_K1, _B, _DELTA = 1.5, 0.75, 1.0


def recency_boost(
    event_date: str,
    *,
    reference_date: date | None = None,
    half_life_days: float = 30.0,
    max_bonus: float = 0.10,
) -> float:
    """Compute bounded exponential recency decay bonus for an ISO date string."""
    if not event_date or half_life_days <= 0 or max_bonus <= 0:
        return 0.0
    try:
        parsed = date.fromisoformat(str(event_date)[:10])
    except ValueError:
        return 0.0
    ref = reference_date or date.today()
    age_days = max(0, (ref - parsed).days)
    return float(max_bonus * (0.5 ** (age_days / float(half_life_days))))


def bm25plus_scores(
    corpus: list[list[str]],
    query: list[str],
    *,
    k1: float = 1.5,
    b: float = 0.75,
    delta: float = 1.0,
) -> list[float]:
    """BM25+ score of every tokenized document in ``corpus`` for ``query``.

    Trotman et al.'s BM25+ with rank-bm25's defaults and idf
    ``log((N + 1) / df)``; a query term no document holds adds nothing.
    rank-bm25 scored the same way, one Python pass per document, and its
    only use of numpy was the arrays it summed into, which kept numpy (about
    40 MB) in every runtime.
    """
    if not corpus:
        return []
    frequencies: list[dict[str, int]] = []
    documents_with: dict[str, int] = {}
    for document in corpus:
        counts: dict[str, int] = {}
        for word in document:
            counts[word] = counts.get(word, 0) + 1
        frequencies.append(counts)
        for word in counts:
            documents_with[word] = documents_with.get(word, 0) + 1
    total = len(corpus)
    average = sum(len(document) for document in corpus) / total or 1.0
    norms = [k1 * (1 - b + b * len(document) / average) for document in corpus]
    scores = [0.0] * total
    for term in query:
        found = documents_with.get(term)
        if not found:
            continue
        idf = math.log((total + 1) / found)
        for index, counts in enumerate(frequencies):
            frequency = counts.get(term, 0)
            if frequency <= 0:
                continue
            scores[index] += idf * (delta + frequency * (k1 + 1) / (norms[index] + frequency))
    return scores


class MemoryBM25Index:
    """Search in one memory workspace; its index follows the Topic files."""

    def __init__(self, memory_dir: str | Path, *, recency_half_life_days: float | None = None):
        self.memory_dir = Path(memory_dir).resolve()
        self._recency_half_life_days = recency_half_life_days
        self._index: TopicIndex | None = None
        self._followed = False

    def refresh(self, wait: float | None = None) -> bool:
        """Bring the index up to the files, in about ``wait`` seconds. Whether it holds all of them."""
        there = TopicIndex.place(self.memory_dir).exists()
        if not there:
            self._index = None      # the workspace was removed, and may have been made again since
        if self._index is None and (there or has_topics(self.memory_dir)):
            # An empty memory gets no file: looking something up leaves no trace.
            self._index = TopicIndex.at(self.memory_dir)
            # The index that versions before the one in SQLite kept beside the workspace.
            stale = self.memory_dir / f"{runtime_dir(self.memory_dir).name}-bm25.json"
            with contextlib.suppress(OSError):
                stale.unlink(missing_ok=True)
        self._followed = True
        return self._index is None or self._index.follow(wait)

    @property
    def index(self) -> TopicIndex | None:
        if not self._followed:
            self.refresh()
        return self._index

    @property
    def events(self) -> list[MemoryEvent]:
        return self.index.events() if self.index is not None else []

    @staticmethod
    def _search_text(event: MemoryEvent) -> str:
        """All that is indexed of an event."""
        return f"{event.content} {place_words(event)} {' '.join(event.dates)}"

    def search(
        self,
        query: str,
        *,
        top_k: int = 8,
        path_prefix: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        rerank: bool = True,
        refresh_index: bool = True,
        recency_half_life_days: float | None = None,
        wait: float | None = None,
        context_terms: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """The events that match ``query`` best, with how each score came about.

        ``wait`` limits how long new files are read before the search begins.
        ``context_terms`` carries optional enrichment terms from recent prior
        turns for short/anaphoric follow-ups without diluting primary coverage.
        """
        window = time_window(date_from, date_to)
        if refresh_index:
            self.refresh(wait)
        index = self.index
        primary_asked = search_terms(query)
        extra_terms = [
            term for term in dict.fromkeys(
                t for raw in (context_terms or ()) for t in content_terms(str(raw))
            )
            if term not in set(primary_asked)
        ]
        asked = _chosen([*primary_asked, *extra_terms])
        if index is None or not asked:
            return []
        half_life = self._recency_half_life_days if recency_half_life_days is None else recency_half_life_days
        where, values = limits(path_prefix_of(path_prefix) if path_prefix else "", window)
        names = set(content_terms(query))
        if extra_terms:
            return index.ask(lambda db: _ranked(
                db, asked, names, set(_DATE_RE.findall(query)) if rerank else set(), where, values,
                max(1, min(int(top_k), 50)), rerank, half_life,
                context_names=set(extra_terms),
            ))
        return index.ask(lambda db: _ranked(
            db, asked, names, set(_DATE_RE.findall(query)) if rerank else set(), where, values,
            max(1, min(int(top_k), 50)), rerank, half_life))


def _chosen(terms: list[str]) -> list[str]:
    if len(terms) <= MOST_TERMS:
        return terms
    return terms[:MOST_TERMS - _LAST_TERMS] + terms[-_LAST_TERMS:]


def limits(prefix: str, window: tuple[date | None, date | None] | None) -> tuple[str, dict[str, Any]]:
    """The events a search may return, as a condition on ``event`` and its values."""
    conditions = []
    values: dict[str, Any] = {}
    if prefix:
        conditions.append("substr(event.path, 1, length(:prefix))=:prefix")
        values["prefix"] = prefix
    if window is not None:
        start, end = window
        conditions.append("EXISTS(SELECT 1 FROM moment WHERE moment.event=event.id "
                          "AND (:until IS NULL OR first<:until) AND (:since IS NULL OR after>:since))")
        values |= {"since": start and start.isoformat(), "until": end and end.isoformat()}
    return " AND ".join(conditions), values


def _ranked(
    db: sqlite3.Connection, asked: Sequence[str], names: set[str], days: set[str], where: str, values: dict[str, Any],
    top_k: int, rerank: bool, half_life: float | None,
    *,
    context_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    if where:
        total, words = db.execute(f"SELECT count(*), sum(length) FROM event WHERE {where}", values).fetchone()
    else:
        total, words = (_state(db, key) for key in ("events", "words"))
    if not total:
        return []
    average = words / total or 1.0
    extra_names = set(context_names or ())

    counts: dict[str, int] = {}
    unread: list[str] = []
    room = MOST_ENTRIES
    known = [(term, *row) for term in asked for row in db.execute("SELECT doc, cnt FROM vocabulary WHERE term=?", (term,))]
    # Of each word: the events that hold it, and whether in the text or in the path and headings.
    raw: dict[int, float] = {}
    entries: dict[str, dict[int, tuple[int, int]]] = {}
    cited: dict[int, int] = {}
    condition = f" AND {where}" if where else ""
    for term, in_events, places in sorted(known, key=lambda row: row[1]):
        if places > room and entries:
            unread.append(term)
            counts[term] = in_events
            continue
        room -= places
        found = db.execute(
            "SELECT doc, count(*), max(col='content'), max(col='place'), event.length, event.cited "
            "FROM occurrence CROSS JOIN event ON event.id=doc "
            f"WHERE term=:term{condition} GROUP BY doc", {**values, "term": term}).fetchall()
        if not found:
            continue
        counts[term] = len(found)
        idf = math.log((total + 1) / len(found))
        term_weight = 0.65 if (term in extra_names and term not in names) else 1.0
        entries[term] = held = {}
        for event, frequency, in_content, in_place, length, has_refs in found:
            norm = _K1 * (1 - _B + _B * length / average)
            raw[event] = raw.get(event, 0.0) + term_weight * idf * (_DELTA + frequency * (_K1 + 1) / (norm + frequency))
            held[event] = in_content, in_place
            cited[event] = has_refs
    dated: set[int] = set()
    for day in days:
        for event, has_refs in db.execute(
                f"SELECT id, cited FROM event WHERE date=:day{condition}", {**values, "day": day}):
            dated.add(event)
            cited[event] = has_refs
            raw.setdefault(event, 0.0)

    best = max(raw.values(), default=0.0)
    telling = [held for term, held in entries.items() if _tells(term)]
    in_text: dict[int, int] = {}
    in_path: dict[int, int] = {}
    if rerank:
        for held in telling:
            for event, (content, place) in held.items():
                in_text[event] = in_text.get(event, 0) + content
                in_path[event] = in_path.get(event, 0) + place
    ages = _ages(db, raw, half_life) if half_life is not None and half_life > 0 else {}
    scores: dict[int, tuple[float, float]] = {}     # final, and what the rules add
    for event, score in raw.items():
        lexical = score / best if best else 0.0
        added = ages.get(event, 0.0)
        if rerank:
            added += (min(0.18, 0.03 * in_text.get(event, 0)) + min(0.15, 0.05 * in_path.get(event, 0))
                      + (0.12 if event in dated else 0.0) + (0.02 if cited[event] else 0.0))
        if lexical > 0 or added > 0.02:
            scores[event] = round(lexical + added, 6), added

    # Equal scores are ordered by their place, so every event as good as the last one shown is read.
    least = sorted((final for final, _ in scores.values()), reverse=True)[:top_k][-1:]
    chosen = [event for event, (final, _) in scores.items() if least and final >= least[0]]
    placed = []
    for at in range(0, len(chosen), 500):
        part = chosen[at:at + 500]
        placed += db.execute(
            f"SELECT id, path, line, event_id FROM event WHERE id IN ({','.join('?' * len(part))})", part).fetchall()
    placed.sort(key=lambda row: (-scores[row[0]][0], *row[1:]))

    placed = placed[:top_k]
    for term in unread:
        entries[term] = {event: (0, 0) for event, *_ in placed if db.execute(
            "SELECT 1 FROM words WHERE words MATCH ? AND rowid=?", (f'"{term}"', event)).fetchone()}
    weights = {term: math.log(1 + total / count) for term, count in counts.items() if term in names}
    whole = sum(weights.values())
    all_names = names | extra_names
    enriched_weights = (
        {term: math.log(1 + total / count) for term, count in counts.items() if term in all_names}
        if extra_names else {}
    )
    enriched_whole = sum(enriched_weights.values())
    results = []
    for event, *_place in placed:
        final, added = scores[event]
        reasons = []
        if rerank:
            text = sorted(term for term, held in entries.items() if _tells(term) and held.get(event, (0, 0))[0])
            path = sorted(term for term, held in entries.items() if _tells(term) and held.get(event, (0, 0))[1])
            reasons += ["exact_terms=" + ",".join(text[:5])] if text else []
            reasons += ["path_heading=" + ",".join(path[:4])] if path else []
            reasons += ["exact_date"] if event in dated else []
            reasons += ["source_grounded"] if cited[event] else []
        if ages.get(event):
            reasons.append(f"recency={ages[event]:.3f}")
        covered = sum(weight for term, weight in weights.items() if event in entries[term])
        primary_cov = (covered / whole) if whole else 0.0
        coverage = primary_cov
        if extra_names and enriched_whole:
            matched_enriched = [term for term in enriched_weights if event in entries[term]]
            min_hits = 1 if len(enriched_weights) <= 1 else 2
            if len(matched_enriched) >= min_hits:
                enriched_cov = sum(enriched_weights[term] for term in matched_enriched) / enriched_whole
                coverage = max(coverage, enriched_cov)
        results.append({
            **asdict(event_of(db.execute(f"SELECT {EVENT} FROM event WHERE id=?", (event,)).fetchone())),
            "bm25_score": round(raw[event], 6),
            "lexical_score": round(raw[event] / best if best else 0.0, 6),
            "rule_adjustment": round(added, 6),
            "final_score": final,
            # The share of the message's content words the event holds, the rare ones counting more. BM25+ gives every
            # event a floor for every word and the final score is relative to the best one, so neither says whether an
            # event is about the message at all. A word no event holds is left out: nothing could match it.
            "coverage": round(coverage, 4),
            "rule_features": reasons,
        })
    return results


def _tells(term: str) -> bool:
    """Whether finding exactly this word says something.

    Short ASCII words (< 3 letters) often appear in unrelated names, whereas
    2-character CJK bigrams (e.g. ``青鸟``, ``缓存``) name specific concepts
    and qualify for exact-term and path/heading reranking.
    """
    return len(term) >= 3 or (len(term) == 2 and not term.isascii())


def _ages(db: sqlite3.Connection, events: dict[int, float], half_life: float | None) -> dict[int, float]:
    """What each event gains for being recent, by its own date or the first one in its text or headings."""
    bonus = {}
    for event in events:
        day, content, headings = db.execute("SELECT date, content, headings FROM event WHERE id=?", (event,)).fetchone()
        if not day:
            found = _DATE_RE.search(content) or _DATE_RE.search(headings)
            day = found.group(0) if found else ""
        bonus[event] = recency_boost(day, half_life_days=float(half_life or 0))
    return bonus


def _state(db: sqlite3.Connection, key: str) -> int:
    row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row[0] if row else 0


#: What a result that cites nothing says instead of its refs.
SOURCE_LINES = {
    "outside": "source: outside file",
    "person": "source: added by person",
}


def source_line(row: dict[str, Any]) -> str:
    """``refs: …`` for a cited result, ``source: …`` for one citing nothing."""
    origin = SOURCE_LINES.get(str(row.get("origin") or ""))
    if origin and not row.get("refs"):
        return f"   {origin}"
    return f"   refs: {', '.join(row.get('refs') or [])}"


def render_search_results(results: list[dict[str, Any]]) -> str:
    if not results:
        return "No BM25 matches."
    blocks = []
    for rank, row in enumerate(results, start=1):
        features = ", ".join(row["rule_features"]) or "none"
        blocks.append(
            f"{rank}. {row['path']}:{row['line']} "
            f"[date={','.join(row['dates']) or 'unknown'}; score={row['final_score']:.4f}; rules={features}]\n"
            f"   {row['content']}\n"
            + source_line(row)
        )
    return "\n".join(blocks)


__all__ = [
    "MemoryBM25Index", "MemoryEvent", "bm25plus_scores", "content_terms", "limits", "recency_boost", "render_search_results",
    "source_line", "tokenize",
]
