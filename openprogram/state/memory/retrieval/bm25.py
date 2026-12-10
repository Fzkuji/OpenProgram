"""Local event-level BM25 retrieval over the memory workspace.

The index is deliberately lexical: it uses no embedding model or vector store.
Topic files are indexed; timeline files are excluded because they duplicate
topic events, and the conversations a Topic cites stay in the chat history.

Topic files are read by the one lenient reader, ``read_topic_file``; this
module only turns the units it returns into events. An event is one cited
claim of a block: a paragraph citing two things in two places is two
events, ``<block>:1`` and ``<block>:2``. A paragraph that cites nothing (a
person's note, a file another tool wrote) is one event under its own ID,
with no refs and its ``origin`` saying where it came from.
"""

from __future__ import annotations

import math
import re
import threading
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from ..markdown.models import MemoryUnit
from ..markdown.parser import read_topic_file, settle_ids, topic_files
from ..workspace_layout import runtime_dir

_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
_CAMEL_SPLIT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+")
# Scripts written without spaces, where a whole run would otherwise become one
# token: CJK ideographs (plus extensions A/B and compatibility), hiragana,
# katakana and hangul syllables.
_UNSEGMENTED_RE = re.compile(
    r"[぀-ヿ㐀-䶿一-鿿豈-﫿가-힯]"
    r"|[\U00020000-\U0002a6df]"
)
_DATE_RE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
_TEMPORAL_VALUE_RE = re.compile(r"\d{4}(?:-\d{2}(?:-\d{2})?)?")
_COMMENT_RE = re.compile(r"<!--.*?-->")
_MARKDOWN_LINK_RE = re.compile(r"\[([^]]+)\]\(([^)]+)\)")


@dataclass(frozen=True)
class MemoryEvent:
    event_id: str
    path: str
    line: int
    headings: list[str]
    date: str
    dates: list[str]
    content: str
    refs: list[str]
    # ``cited``, ``person`` or ``outside``: see ``MemoryUnit.origin``.
    origin: str = "cited"


def tokenize(text: str) -> list[str]:
    """Tokenize lexical text without language-model dependencies.

    Space-delimited scripts split on word boundaries; mixed-case identifiers
    (``camelCase`` / ``PascalCase``) additionally emit sub-tokens while keeping
    the folded whole token first. Scripts written without spaces are additionally
    indexed per character and as adjacent pairs.
    """
    tokens = []
    for token in _WORD_RE.findall(text):
        folded = token.casefold()
        tokens.append(folded)
        if token.isascii() and any("A" <= ch <= "Z" for ch in token) and any("a" <= ch <= "z" for ch in token):
            parts = _CAMEL_SPLIT_RE.findall(token)
            if len(parts) >= 2:
                tokens.extend(part.casefold() for part in parts if part)
        characters = _UNSEGMENTED_RE.findall(folded)
        if len(characters) < 2 or len(characters) != len(folded):
            continue
        tokens.extend(characters)
        tokens.extend(
            first + second
            for first, second in zip(characters, characters[1:])
        )
    return tokens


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


#: Words that say nothing about a subject: function words, and what a person
#: types to acknowledge or keep a conversation going ("ok", "继续").
STOPWORDS = frozenset("""
a an the and or but if so of to in on at for with from by about as into onto
is are was were be been being am do does did done have has had will would
can could should shall may might must it its this that these those there here
i me my mine you your yours we us our he she they them their his her
what which who whom whose how why when where
not no yes yeah yep ok okay okey k kk sure fine cool great nice good thanks
thank thx ty please pls continue go keep going on next again more also too
just now then let lets hi hello hey done right alright
""".split()) | frozenset({
    "继续", "好的", "好吧", "好", "嗯", "嗯嗯", "哦", "噢", "行", "行吧", "可以",
    "对", "对的", "是的", "谢谢", "多谢", "收到", "明白", "知道了", "没问题",
    "请", "一下", "然后", "接着", "下一步", "开始",
})
#: Characters of unsegmented scripts that only bind a sentence together.
_STOP_CHARACTERS = frozenset("的了吗呢吧啊呀嘛")
#: The multi-character fillers, longest first, cut out of a Chinese run.
_RUN_FILLERS = sorted(
    (word for word in STOPWORDS if _UNSEGMENTED_RE.match(word) and len(word) > 1),
    key=len, reverse=True,
)


def content_terms(text: str) -> list[str]:
    """The words of ``text`` that name something, as index tokens.

    Stopwords and fillers are left out. A run of an unsegmented script loses
    its fillers and binding characters first, and the pieces left become
    their adjacent pairs (a lone character stands as itself), the same
    pairs ``tokenize`` indexes. Empty for "ok 继续" or "thanks": a message
    that names nothing.
    """
    terms: list[str] = []
    for token in _WORD_RE.findall(text):
        word = token.casefold()
        if word in STOPWORDS:
            continue
        characters = _UNSEGMENTED_RE.findall(word)
        if len(characters) != len(word):
            terms.append(word)
            continue
        for filler in _RUN_FILLERS:
            word = word.replace(filler, " ")
        for piece in "".join(
            " " if char in _STOP_CHARACTERS else char for char in word
        ).split():
            if piece in STOPWORDS:
                continue
            if len(piece) == 1:
                terms.append(piece)
            else:
                terms.extend(a + b for a, b in zip(piece, piece[1:]))
    return list(dict.fromkeys(terms))


def _clean_markdown(text: str) -> str:
    text = _MARKDOWN_LINK_RE.sub(r"\1", text)
    text = _COMMENT_RE.sub(" ", text)
    return " ".join(text.split())


def temporal_bounds(value: str) -> tuple[date, date]:
    """Expand a year, month, or day to a half-open calendar interval."""
    value = str(value).strip()
    if not _TEMPORAL_VALUE_RE.fullmatch(value):
        raise ValueError(f"invalid temporal value: {value}")
    parts = value.split("-")
    year = int(parts[0])
    try:
        if len(parts) == 1:
            return date(year, 1, 1), date(year + 1, 1, 1)
        month = int(parts[1])
        start = date(year, month, int(parts[2]) if len(parts) == 3 else 1)
        if len(parts) == 3:
            return start, start + timedelta(days=1)
        end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
        return start, end
    except ValueError as error:
        raise ValueError(f"invalid temporal value: {value}") from error


def _normalize_path_prefix(path_prefix: str) -> str:
    """Resolve a search prefix against the indexed roots.

    A prefix may name the root ("topics"), a path under it
    ("topics/tooling"), or a path relative to topics ("tooling"). Compare the
    bare root name, not the slash-stripped string: stripping "topics/" down to
    "topics" and then testing for a "topics/" prefix fails, which silently
    rewrote the most common query into "topics/topics" and matched nothing.
    """
    normalized = path_prefix.strip().strip("/")
    if not normalized:
        return ""
    head = normalized.split("/", 1)[0]
    if head == "topics":
        return normalized
    return f"topics/{normalized}"


def event_matches_path_prefix(event_path: str, normalized: str) -> bool:
    return event_path.startswith(normalized)


def _query_time_window(
    date_from: str | None, date_to: str | None
) -> tuple[date | None, date | None] | None:
    if not date_from and not date_to:
        return None
    try:
        start = temporal_bounds(date_from)[0] if date_from else None
    except ValueError as error:
        raise ValueError(f"invalid date_from: {date_from}") from error
    try:
        end = temporal_bounds(date_to)[1] if date_to else None
    except ValueError as error:
        raise ValueError(f"invalid date_to: {date_to}") from error
    if start is not None and end is not None and start >= end:
        raise ValueError("date_from must not be after date_to")
    return start, end


def _event_overlaps_window(
    event: MemoryEvent, window: tuple[date | None, date | None] | None
) -> bool:
    if window is None:
        return True
    query_start, query_end = window
    for value in event.dates:
        try:
            event_start, event_end = temporal_bounds(value)
        except ValueError:
            continue
        if (query_end is None or event_start < query_end) and (
            query_start is None or query_start < event_end
        ):
            return True
    return False


def unit_events(units: list[MemoryUnit]) -> list[MemoryEvent]:
    """Every paragraph of ``units`` as events: one per cited claim, or one
    for the whole paragraph when it cites nothing.

    Whatever a Topic file holds is memory and is found by search; whether
    it cites is said in the result, not decided by admission. A merged
    paragraph is one unit per absorbed ID; its events go under the last,
    its own.
    """
    own: dict[tuple[str, int], MemoryUnit] = {}
    for unit in units:
        own[(unit.topic_path, unit.created_order)] = unit
    events = []
    for unit in own.values():
        if not unit.source_refs:
            content = _clean_markdown(unit.content)
            if content:
                events.append(MemoryEvent(
                    event_id=unit.memory_id,
                    path=f"topics/{unit.topic_path}",
                    line=unit.line,
                    headings=list(unit.headings),
                    date="",
                    dates=[],
                    content=content,
                    refs=[],
                    origin=unit.origin,
                ))
            continue
        claims: dict[int, list] = {}
        for annotation in unit.evidence:
            claims.setdefault(annotation.claim, []).append(annotation)
        for claim, annotations in sorted(claims.items()):
            dates = list(dict.fromkeys(a.when for a in annotations if a.when))
            refs = list(dict.fromkeys(
                ref for a in annotations for ref in a.source_refs
            ))
            content = _clean_markdown(annotations[0].quote)
            if not content or not refs:
                continue
            if dates and not content.startswith("["):
                content = f"[{'; '.join(dates)}] {content}"
            events.append(MemoryEvent(
                event_id=f"{unit.memory_id}:{claim}",
                path=f"topics/{unit.topic_path}",
                line=unit.line,
                headings=list(unit.headings),
                date=dates[0] if dates else "",
                dates=dates,
                content=content,
                refs=refs,
            ))
    return events


def topic_events(memory_dir: Path, files: dict[str, Path]) -> list[MemoryEvent]:
    """Every event of the indexable ``files`` (keyed ``topics/...``)."""
    from ..management.ownership import outside_paths

    topics = Path(memory_dir).resolve() / "topics"
    try:
        outside = outside_paths(Path(memory_dir).resolve())
    except Exception:  # noqa: BLE001 - provenance never stops recall
        outside = set()
    read = [
        (
            relative.removeprefix("topics/"),
            read_topic_file(
                path, topics,
                outside=relative.removeprefix("topics/") in outside,
            )[0],
        )
        for relative, path in sorted(files.items())
    ]
    return unit_events(settle_ids(read).units)


def _indexable_files(
    memory_dir: Path,
    files: list[Path] | tuple[Path, ...] | None = None,
) -> dict[str, Path]:
    root = memory_dir.resolve()
    candidates = topic_files(root / "topics") if files is None else iter(files)

    result = {}
    for candidate in candidates:
        path = Path(candidate)
        path = (root / path).resolve() if not path.is_absolute() else path.resolve()
        try:
            relative = path.relative_to(root)
        except ValueError as error:
            raise ValueError("index path escapes memory workspace") from error
        if (
            len(relative.parts) >= 2
            and relative.parts[0] == "topics"
            and path.suffix.lower() == ".md"
            and path.is_file()
            and not path.is_symlink()
        ):
            result[relative.as_posix()] = path
    return result


class MemoryBM25Index:
    """Incrementally parsed local Topic BM25 index with inverted posting lists."""

    def __init__(
        self,
        memory_dir: str | Path,
        *,
        files: list[Path] | tuple[Path, ...] | None = None,
        recency_half_life_days: float | None = None,
    ):
        self.memory_dir = Path(memory_dir).resolve()
        self.topics_dir = self.memory_dir / "topics"
        self._visible_files = None if files is None else tuple(files)
        self._recency_half_life_days = recency_half_life_days
        self._lock = threading.RLock()
        self.events: list[MemoryEvent] = []
        self._doc_tokens: list[list[str]] = []
        self._doc_token_sets: list[set[str]] = []
        self._doc_lengths: list[int] = []
        self._postings: dict[str, list[tuple[int, int]]] = {}
        self._date_postings: dict[str, list[int]] = {}
        # A per-file cache from before the one reader; reading the whole
        # tree costs tens of milliseconds, and ``inspect`` keeps the index
        # until the workspace changes.
        stale = self.memory_dir / f"{runtime_dir(self.memory_dir).name}-bm25.json"
        if files is None and stale.is_file():
            try:
                stale.unlink()
            except OSError:
                pass
        self.refresh()

    def refresh(self) -> None:
        with self._lock:
            self.events = topic_events(
                self.memory_dir,
                _indexable_files(self.memory_dir, self._visible_files),
            )
            self._build_inverted_index()

    def _build_inverted_index(self) -> None:
        doc_tokens: list[list[str]] = []
        doc_token_sets: list[set[str]] = []
        doc_lengths: list[int] = []
        postings: dict[str, list[tuple[int, int]]] = {}
        date_postings: dict[str, list[int]] = {}
        for idx, event in enumerate(self.events):
            tokens = tokenize(self._search_text(event))
            doc_tokens.append(tokens)
            doc_token_sets.append(set(tokens))
            doc_lengths.append(len(tokens))
            counts: dict[str, int] = {}
            for tok in tokens:
                counts[tok] = counts.get(tok, 0) + 1
            for tok, freq in counts.items():
                postings.setdefault(tok, []).append((idx, freq))
            if event.date:
                date_postings.setdefault(event.date, []).append(idx)
        self._doc_tokens = doc_tokens
        self._doc_token_sets = doc_token_sets
        self._doc_lengths = doc_lengths
        self._postings = postings
        self._date_postings = date_postings

    @staticmethod
    def _search_text(event: MemoryEvent) -> str:
        path = event.path.removeprefix("topics/").replace("/", " ").replace("_", " ")
        headings = " ".join(event.headings)
        return f"{event.content} {path} {headings} {' '.join(event.dates)}"

    @staticmethod
    def _rule_adjustment(event: MemoryEvent, query: str, tokens: list[str]) -> tuple[float, list[str]]:
        adjustment = 0.0
        reasons: list[str] = []
        content_tokens = set(tokenize(event.content))
        path_tokens = set(tokenize(event.path + " " + " ".join(event.headings)))
        significant = {token for token in tokens if len(token) >= 3}

        entity_hits = significant & content_tokens
        if entity_hits:
            bonus = min(0.18, 0.03 * len(entity_hits))
            adjustment += bonus
            reasons.append("exact_terms=" + ",".join(sorted(entity_hits)[:5]))

        path_hits = significant & path_tokens
        if path_hits:
            bonus = min(0.15, 0.05 * len(path_hits))
            adjustment += bonus
            reasons.append("path_heading=" + ",".join(sorted(path_hits)[:4]))

        query_dates = set(_DATE_RE.findall(query))
        if query_dates and event.date in query_dates:
            adjustment += 0.12
            reasons.append("exact_date")

        if event.refs:
            adjustment += 0.02
            reasons.append("source_grounded")
        return adjustment, reasons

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
    ) -> list[dict[str, Any]]:
        if refresh_index:
            self.refresh()
        query_tokens = tokenize(query)
        if not query_tokens or not self.events:
            return []

        time_window = _query_time_window(date_from, date_to)
        normalized_prefix = _normalize_path_prefix(path_prefix) if path_prefix else None
        with self._lock:
            events = self.events
            doc_lengths = self._doc_lengths
            doc_token_sets = self._doc_token_sets
            postings = self._postings
            date_postings = self._date_postings

        allowed_indices: list[int] = []
        allowed_set: set[int] = set()
        for idx, event in enumerate(events):
            if normalized_prefix and not event_matches_path_prefix(event.path, normalized_prefix):
                continue
            if not _event_overlaps_window(event, time_window):
                continue
            allowed_indices.append(idx)
            allowed_set.add(idx)
        if not allowed_indices:
            return []

        total = len(allowed_indices)
        average = (sum(doc_lengths[idx] for idx in allowed_indices) / total) or 1.0
        k1, b, delta = 1.5, 0.75, 1.0

        raw_scores: dict[int, float] = {}
        for term in query_tokens:
            term_postings = postings.get(term)
            if not term_postings:
                continue
            filtered = [(idx, freq) for idx, freq in term_postings if idx in allowed_set]
            if not filtered:
                continue
            idf = math.log((total + 1) / len(filtered))
            for idx, frequency in filtered:
                norm = k1 * (1 - b + b * doc_lengths[idx] / average)
                raw_scores[idx] = raw_scores.get(idx, 0.0) + idf * (
                    delta + frequency * (k1 + 1) / (norm + frequency)
                )

        # Include any non-lexical matches that match exact query dates when reranking.
        candidate_hit_ids = set(raw_scores.keys())
        if rerank:
            for dstr in _DATE_RE.findall(query):
                for idx in date_postings.get(dstr, ()):
                    if idx in allowed_set:
                        candidate_hit_ids.add(idx)

        max_positive = max((score for score in raw_scores.values() if score > 0), default=0.0)
        q_terms = content_terms(query)
        coverage_fn = _coverage_from_sets(q_terms, [doc_token_sets[idx] for idx in allowed_indices], allowed_indices)
        half_life = (
            recency_half_life_days
            if recency_half_life_days is not None
            else self._recency_half_life_days
        )
        results = []
        for idx in candidate_hit_ids:
            event = events[idx]
            raw = float(raw_scores.get(idx, 0.0))
            lexical = raw / max_positive if max_positive else 0.0
            adjustment, reasons = self._rule_adjustment(event, query, query_tokens) if rerank else (0.0, [])
            if half_life is not None and half_life > 0:
                eff_date = event.date
                if not eff_date:
                    m = _DATE_RE.search(event.content) or _DATE_RE.search(" ".join(event.headings))
                    eff_date = m.group(0) if m else ""
                rec_bonus = recency_boost(eff_date, half_life_days=float(half_life))
                if rec_bonus > 0:
                    adjustment += rec_bonus
                    reasons = [*reasons, f"recency={rec_bonus:.3f}"]
            final = lexical + adjustment
            if lexical <= 0 and adjustment <= 0.02:
                continue
            results.append({
                **asdict(event),
                "bm25_score": round(raw, 6),
                "lexical_score": round(lexical, 6),
                "rule_adjustment": round(adjustment, 6),
                "final_score": round(final, 6),
                "coverage": round(coverage_fn(idx), 4),
                "rule_features": reasons,
            })

        results.sort(key=lambda row: (-row["final_score"], row["path"], row["line"], row["event_id"]))
        return results[: max(1, min(int(top_k), 50))]


def _coverage_from_sets(
    terms: list[str],
    documents: list[set[str]],
    doc_indices: list[int],
):
    total = len(documents)
    weights = {}
    for term in terms:
        frequency = sum(term in document for document in documents)
        if frequency:
            weights[term] = math.log(1 + total / frequency)
    whole = sum(weights.values())
    doc_by_idx = dict(zip(doc_indices, documents))

    def share(doc_index: int) -> float:
        if not whole:
            return 0.0
        document = doc_by_idx.get(doc_index)
        if not document:
            return 0.0
        return sum(w for term, w in weights.items() if term in document) / whole

    return share


def _coverage(terms: list[str], corpus: list[list[str]]):
    """``coverage(i)``: the share of the query's content terms document ``i``
    holds, each weighted by its inverse document frequency.

    BM25Plus gives every document a floor for every query term, and the
    final score is normalized to the best hit, so neither says whether a
    hit is about the query at all. This does: 0 for a hit that holds none
    of the words that name something, 1 for one that holds them all. A
    term no document holds is left out, since nothing could match it.
    """
    documents = [set(tokens) for tokens in corpus]
    total = len(documents)
    weights = {}
    for term in terms:
        frequency = sum(term in document for document in documents)
        if frequency:
            weights[term] = math.log(1 + total / frequency)
    whole = sum(weights.values())

    def share(index: int) -> float:
        if not whole:
            return 0.0
        document = documents[index]
        return sum(w for term, w in weights.items() if term in document) / whole

    return share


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
