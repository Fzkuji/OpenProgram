"""Lightweight, privacy-preserving recall and citation usage tracking.

Records opaque block IDs, workspace-relative topic paths, recall/citation hit
counts and UTC timestamps in ``<runtime_dir>/recall-usage.json`` — never query
text, message prose, or session IDs.

Nightly and scoped organize passes, ``MEMORY.md`` map fitting, and
``topics/core.md`` overflow rendering read this signal so actively useful facts
stay promoted while stale, never-cited facts decay gracefully.
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .._io import atomic_write
from ..workspace_layout import ensure_runtime_dir, runtime_dir

logger = logging.getLogger(__name__)

USAGE_FILE = "recall-usage.json"
USAGE_SCHEMA_VERSION = 1

#: Exponential decay half-life (days) for recall/citation utility scores.
DECAY_HALF_LIFE_DAYS = 30.0
#: Grace period and staleness horizon (days) before an un-recalled block is
#: flagged as a pruning/demotion candidate.
STALE_DAYS = 30
#: Minimum utility score to classify a block as frequently recalled ("hot").
HOT_MIN_UTILITY = 0.5
#: Weight multiplier for explicit/hidden model citations over automatic recalls.
CITATION_WEIGHT = 2.0

#: Hidden citation marker embedded by a model and stripped before display
#: (e.g. ``<!-- mem-cite:aa000001,bb000002 -->``).
HIDDEN_CITATION_RE = re.compile(r"<!--\s*mem-cite:([A-Za-z0-9_~:,./#\^ -]+)\s*-->")
_TOKEN_ID_RE = re.compile(r"(?:#\^)?([A-Za-z0-9_~-]+)$")
_WRITE_LOCK = threading.Lock()


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _parse_temporal_age_days(value: str | None, now: datetime) -> float | None:
    """Approximate age in days from a YYYY, YYYY-MM, or YYYY-MM-DD value."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    try:
        if len(text) >= 10:
            parsed = date.fromisoformat(text[:10])
        elif len(text) == 7:
            year, month = (int(part) for part in text.split("-", 1))
            parsed = date(year, month, 1)
        elif len(text) == 4 and text.isdigit():
            parsed = date(int(text), 1, 1)
        else:
            return None
    except ValueError:
        return None
    return float(max(0, (now.date() - parsed).days))


def block_id_from_event(event_id: str) -> str:
    """Canonical paragraph block ID from an event ID (``<block>:<claim>``)."""
    raw = str(event_id or "").strip().lstrip("^")
    if not raw:
        return ""
    block, _, claim = raw.rpartition(":")
    if block and claim.isdigit():
        return block
    return raw


def _normalize_topic_path(topic_path: str) -> str:
    raw = str(topic_path or "").strip()
    if not raw:
        return ""
    # Strip optional layer prefix (e.g. ``project:topics/api.md``).
    if ":" in raw:
        head, _, rest = raw.partition(":")
        if rest.startswith("topics/") and "/" not in head:
            raw = rest
    if not raw.startswith("topics/") and raw.endswith(".md"):
        raw = f"topics/{raw}"
    return raw


def _path(memory_dir: Path | str, *, create_dir: bool = False) -> Path:
    root = Path(memory_dir)
    base = ensure_runtime_dir(root) if create_dir else runtime_dir(root)
    return base / USAGE_FILE


def _empty() -> dict[str, Any]:
    return {"version": USAGE_SCHEMA_VERSION, "blocks": {}, "topics": {}}


def _safe_int(value: Any) -> int:
    """Parse a non-negative integer counter, degrading corrupt values to 0."""
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def load(memory_dir: Path | str) -> dict[str, Any]:
    """Read stored usage counters. Missing or corrupt files read as empty."""
    path = _path(memory_dir)
    if not path.is_file():
        return _empty()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty()
    if not isinstance(payload, dict):
        return _empty()
    blocks: dict[str, dict[str, Any]] = {}
    raw_blocks = payload.get("blocks")
    if isinstance(raw_blocks, dict):
        for key, entry in raw_blocks.items():
            if not isinstance(entry, dict):
                continue
            bid = str(key).strip()
            if not bid:
                continue
            blocks[bid] = {
                "topic": _normalize_topic_path(str(entry.get("topic") or "")),
                "hits": _safe_int(entry.get("hits")),
                "citations": _safe_int(entry.get("citations")),
                "first_recalled_at": str(entry.get("first_recalled_at") or ""),
                "last_recalled_at": str(entry.get("last_recalled_at") or ""),
            }
    topics: dict[str, dict[str, Any]] = {}
    raw_topics = payload.get("topics")
    if isinstance(raw_topics, dict):
        for key, entry in raw_topics.items():
            if not isinstance(entry, dict):
                continue
            tpath = _normalize_topic_path(str(key))
            if not tpath:
                continue
            topics[tpath] = {
                "hits": _safe_int(entry.get("hits")),
                "citations": _safe_int(entry.get("citations")),
                "last_recalled_at": str(entry.get("last_recalled_at") or ""),
            }
    return {"version": USAGE_SCHEMA_VERSION, "blocks": blocks, "topics": topics}


def _save(memory_dir: Path | str, payload: dict[str, Any]) -> None:
    path = _path(memory_dir, create_dir=True)
    rendered = json.dumps(
        {
            "version": USAGE_SCHEMA_VERSION,
            "blocks": dict(sorted(payload.get("blocks", {}).items())),
            "topics": dict(sorted(payload.get("topics", {}).items())),
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    atomic_write(path, rendered, mode=0o600)


def record_recalls(
    memory_dir: Path | str,
    items: Iterable[tuple[str, str]],
    *,
    now: datetime | None = None,
) -> int:
    """Record ``(block_id, topic_path)`` entries retrieved and injected into a turn.

    Deduplicates within a single call so multi-claim hits from the same
    paragraph count once per turn. Never raises.
    """
    unique: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw_block, raw_topic in items:
        block_id = block_id_from_event(raw_block)
        topic = _normalize_topic_path(raw_topic)
        if not block_id and not topic:
            continue
        pair = (block_id, topic)
        if pair not in seen:
            seen.add(pair)
            unique.append(pair)
    if not unique:
        return 0
    stamp = _utc_now(now).isoformat()
    try:
        with _WRITE_LOCK:
            data = load(memory_dir)
            blocks = data["blocks"]
            topics = data["topics"]
            seen_topics: set[str] = set()
            for block_id, topic in unique:
                if block_id:
                    entry = blocks.setdefault(block_id, {
                        "topic": topic,
                        "hits": 0,
                        "citations": 0,
                        "first_recalled_at": stamp,
                        "last_recalled_at": stamp,
                    })
                    entry["hits"] = _safe_int(entry.get("hits")) + 1
                    if topic:
                        entry["topic"] = topic
                    if not entry.get("first_recalled_at"):
                        entry["first_recalled_at"] = stamp
                    entry["last_recalled_at"] = stamp
                if topic and topic not in seen_topics:
                    seen_topics.add(topic)
                    t_entry = topics.setdefault(topic, {
                        "hits": 0,
                        "citations": 0,
                        "last_recalled_at": stamp,
                    })
                    t_entry["hits"] = _safe_int(t_entry.get("hits")) + 1
                    t_entry["last_recalled_at"] = stamp
            _save(memory_dir, data)
        return len(unique)
    except Exception as exc:  # noqa: BLE001 - tracking must never fail recall
        logger.debug("memory: recall usage not recorded: %s", exc)
        return 0


def extract_hidden_citations(text: str) -> list[str]:
    """Extract canonical block IDs from hidden ``<!-- mem-cite:... -->`` markers."""
    if not text or "mem-cite:" not in text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in HIDDEN_CITATION_RE.finditer(text):
        for raw_token in re.split(r"[\s,]+", match.group(1).strip()):
            token = raw_token.strip()
            if not token:
                continue
            m = _TOKEN_ID_RE.search(token)
            if not m:
                continue
            block_id = block_id_from_event(m.group(1))
            if block_id and block_id not in seen:
                seen.add(block_id)
                found.append(block_id)
    return found


def strip_hidden_citations(text: str) -> str:
    """Remove hidden ``<!-- mem-cite:... -->`` markers from user-visible text."""
    if not text or "mem-cite:" not in text:
        return text
    pat = HIDDEN_CITATION_RE.pattern
    # Remove marker-only lines cleanly without disturbing leading indentation.
    cleaned = re.sub(rf"(?m)^[ \t]*{pat}[ \t]*\r?\n", "", text)
    cleaned = re.sub(rf"\r?\n[ \t]*{pat}[ \t]*$", "", cleaned)
    # Remove trailing or inline markers and only horizontal padding they leave behind.
    cleaned = re.sub(rf"[ \t]*{pat}[ \t]*(?=\r?\n|$)", "", cleaned)
    cleaned = re.sub(rf"[ \t]*{pat}(?=[ \t])", "", cleaned)
    return HIDDEN_CITATION_RE.sub("", cleaned)


def consume_hidden_citations(text: str) -> tuple[str, list[str]]:
    """Extract hidden citation block IDs and return ``(cleaned_text, block_ids)``."""
    ids = extract_hidden_citations(text)
    if not ids:
        return text, []
    return strip_hidden_citations(text), ids


def record_citations(
    memory_dir: Path | str,
    block_ids: Iterable[str],
    *,
    topic_by_block: dict[str, str] | None = None,
    now: datetime | None = None,
) -> int:
    """Record explicit or hidden-marker citations for memory blocks. Never raises."""
    ids: list[str] = []
    seen: set[str] = set()
    for raw in block_ids:
        bid = block_id_from_event(raw)
        if bid and bid not in seen:
            seen.add(bid)
            ids.append(bid)
    if not ids:
        return 0
    stamp = _utc_now(now).isoformat()
    resolved_topics = dict(topic_by_block or {})
    try:
        root = Path(memory_dir)
        if not resolved_topics and (root / "topics").is_dir():
            from ..markdown.parser import read_topic_tree

            for unit in read_topic_tree(root / "topics").units:
                resolved_topics.setdefault(unit.memory_id, f"topics/{unit.topic_path}")
        with _WRITE_LOCK:
            data = load(root)
            blocks = data["blocks"]
            topics = data["topics"]
            seen_topics: set[str] = set()
            for bid in ids:
                existing = blocks.get(bid)
                topic = _normalize_topic_path(
                    resolved_topics.get(bid) or (existing.get("topic") if existing else "")
                )
                entry = blocks.setdefault(bid, {
                    "topic": topic,
                    "hits": 0,
                    "citations": 0,
                    "first_recalled_at": stamp,
                    "last_recalled_at": stamp,
                })
                entry["citations"] = _safe_int(entry.get("citations")) + 1
                if topic:
                    entry["topic"] = topic
                if not entry.get("first_recalled_at"):
                    entry["first_recalled_at"] = stamp
                entry["last_recalled_at"] = stamp
                if topic and topic not in seen_topics:
                    seen_topics.add(topic)
                    t_entry = topics.setdefault(topic, {
                        "hits": 0,
                        "citations": 0,
                        "last_recalled_at": stamp,
                    })
                    t_entry["citations"] = _safe_int(t_entry.get("citations")) + 1
                    t_entry["last_recalled_at"] = stamp
            _save(root, data)
        return len(ids)
    except Exception as exc:  # noqa: BLE001
        logger.debug("memory: citation usage not recorded: %s", exc)
        return 0


def block_utility(
    entry: dict[str, Any],
    *,
    now: datetime | None = None,
    half_life_days: float = DECAY_HALF_LIFE_DAYS,
) -> float:
    """Decayed utility score combining recall hits and weighted citations."""
    hits = _safe_int(entry.get("hits"))
    citations = _safe_int(entry.get("citations"))
    weighted = hits + CITATION_WEIGHT * citations
    if weighted <= 0:
        return 0.0
    ref = _utc_now(now)
    last = _parse_dt(entry.get("last_recalled_at"))
    if last is None:
        decay = 0.5
    elif half_life_days <= 0:
        decay = 1.0
    else:
        age_days = max(0.0, (ref - last).total_seconds() / 86_400.0)
        decay = 0.5 ** (age_days / float(half_life_days))
    return round(math.log1p(weighted) * decay, 6)


def block_utilities(
    memory_dir: Path | str, *, now: datetime | None = None,
) -> dict[str, float]:
    """Map of ``block_id -> decayed utility score`` for every tracked block."""
    data = load(memory_dir)
    ref = _utc_now(now)
    return {
        bid: score
        for bid, entry in data["blocks"].items()
        if (score := block_utility(entry, now=ref)) > 0.0
    }


def topic_utilities(
    memory_dir: Path | str, *, now: datetime | None = None,
) -> dict[str, float]:
    """Map of ``topics/<path> -> decayed utility score`` for tracked topics."""
    data = load(memory_dir)
    ref = _utc_now(now)
    return {
        topic: score
        for topic, entry in data["topics"].items()
        if (score := block_utility(entry, now=ref)) > 0.0
    }


def topic_activity(
    memory_dir: Path | str, *, now: datetime | None = None,
) -> list[str]:
    """Tracked topic paths ordered by decayed utility (highest first)."""
    scores = topic_utilities(memory_dir, now=now)
    return [
        topic for topic, _score in sorted(
            scores.items(), key=lambda kv: (-kv[1], kv[0]),
        )
    ]


def _unit_age_days(
    unit: Any, first_seen_days: dict[str, str], now: datetime,
) -> float | None:
    """Best-effort age (days) of a unit from its latest evidence date or first-seen day."""
    candidates: list[float] = []
    for annotation in getattr(unit, "evidence", ()) or ():
        age = _parse_temporal_age_days(getattr(annotation, "when", None), now)
        if age is not None:
            candidates.append(age)
    unit_when = _parse_temporal_age_days(getattr(unit, "when", None), now)
    if unit_when is not None:
        candidates.append(unit_when)
    recorded = _parse_temporal_age_days(first_seen_days.get(unit.memory_id), now)
    if recorded is not None:
        candidates.append(recorded)
    return min(candidates) if candidates else None


def classify_usage(
    memory_dir: Path | str,
    topic_paths: Iterable[str] | None = None,
    *,
    now: datetime | None = None,
    stale_days: int = STALE_DAYS,
) -> dict[str, Any]:
    """Classify blocks into actively useful (hot) and stale never-cited candidates.

    ``topic_paths`` limits stale-candidate scanning to those files (e.g. an
    organize chunk); hot non-core blocks across the workspace are also checked
    when ``topics/core.md`` is in scope so actively useful facts can be promoted.
    """
    root = Path(memory_dir)
    topics_root = root / "topics"
    if not topics_root.is_dir():
        return {"hot_blocks": [], "stale_blocks": [], "topic_scores": {}}
    ref = _utc_now(now)
    data = load(root)
    blocks_meta = data["blocks"]
    from ..markdown.parser import read_topic_tree
    from . import first_seen

    tree = read_topic_tree(topics_root)
    first_seen_days = first_seen.load(root)
    # A block without a count says nothing about its use until the counting itself has run that long.
    began = min(filter(None, (_parse_dt(one.get("first_recalled_at")) for one in blocks_meta.values())), default=None)
    counted_long = began is not None and (ref - began).total_seconds() >= stale_days * 86_400
    scope_set = (
        {_normalize_topic_path(p) for p in topic_paths}
        if topic_paths is not None else None
    )

    hot_blocks: list[dict[str, Any]] = []
    stale_blocks: list[dict[str, Any]] = []
    topic_scores: dict[str, float] = {}

    for unit in tree.units:
        tpath = f"topics/{unit.topic_path}"
        in_scope = scope_set is None or tpath in scope_set
        entry = blocks_meta.get(unit.memory_id) or {}
        hits = _safe_int(entry.get("hits"))
        citations = _safe_int(entry.get("citations"))
        utility = block_utility(entry, now=ref) if entry else 0.0
        last_dt = _parse_dt(entry.get("last_recalled_at"))
        last_age = (
            max(0.0, (ref - last_dt).total_seconds() / 86_400.0)
            if last_dt is not None else None
        )
        if utility >= HOT_MIN_UTILITY:
            topic_scores[tpath] = topic_scores.get(tpath, 0.0) + utility
            if in_scope or (scope_set is not None and "topics/core.md" in scope_set):
                hot_blocks.append({
                    "memory_id": unit.memory_id,
                    "topic": tpath,
                    "hits": hits,
                    "citations": citations,
                    "utility": utility,
                    "last_recalled_at": str(entry.get("last_recalled_at") or ""),
                    "in_core": tpath == "topics/core.md",
                })
            continue
        if not in_scope:
            continue
        # ``topics/core.md`` is always injected into the system prompt and is
        # rarely matched by per-turn search; never classify core standing rules
        # as stale for having zero search hits.
        if tpath == "topics/core.md":
            continue
        age_days = _unit_age_days(unit, first_seen_days, ref)
        never_used_and_old = (
            counted_long and hits == 0 and citations == 0
            and age_days is not None and age_days >= stale_days
        )
        long_dormant = (
            last_age is not None
            and last_age >= stale_days * 2
            and utility < 0.15
        )
        if never_used_and_old or long_dormant:
            staleness = (
                int(age_days) if never_used_and_old and age_days is not None
                else int(last_age or stale_days)
            )
            stale_blocks.append({
                "memory_id": unit.memory_id,
                "topic": tpath,
                "hits": hits,
                "citations": citations,
                "age_days": staleness,
                "last_recalled_at": str(entry.get("last_recalled_at") or ""),
                "in_core": False,
            })
            topic_scores[tpath] = topic_scores.get(tpath, 0.0) + 0.1

    hot_blocks.sort(key=lambda item: (-item["utility"], item["topic"], item["memory_id"]))
    stale_blocks.sort(
        key=lambda item: (-item["age_days"], item["topic"], item["memory_id"])
    )
    return {
        "hot_blocks": hot_blocks,
        "stale_blocks": stale_blocks,
        "topic_scores": topic_scores,
    }


def format_usage_guidance(
    memory_dir: Path | str,
    topic_paths: Iterable[str],
    *,
    now: datetime | None = None,
    stale_days: int = STALE_DAYS,
    max_items: int = 12,
) -> str:
    """Concise usage feedback section handed to the organize agent."""
    report = classify_usage(
        memory_dir, topic_paths, now=now, stale_days=stale_days,
    )
    hot = report["hot_blocks"][:max_items]
    stale = report["stale_blocks"][:max_items]
    if not hot and not stale:
        return ""
    lines = ["Recall & citation usage (privacy-preserving counters):"]
    if hot:
        lines.append(
            "Frequently recalled or cited (keep active; promote stable cross-session "
            "preferences/rules into `topics/core.md` and keep prominent in `MEMORY.md`):"
        )
        for item in hot:
            last = item["last_recalled_at"][:10] if item["last_recalled_at"] else "unknown"
            cite_part = f", cited {item['citations']}x" if item["citations"] else ""
            lines.append(
                f"- `{item['topic']}#^{item['memory_id']}` "
                f"(recalled {item['hits']}x{cite_part}, last {last}, score {item['utility']:.2f})"
            )
    if stale:
        lines.append(
            f"Stale subject-topic blocks (older than {stale_days} days with zero recent "
            "recalls or explicit reads — consolidate or delete if obsolete; never remove "
            "standing rules in `topics/core.md` solely for low search hits):"
        )
        for item in stale:
            last = (
                f"last recalled {item['last_recalled_at'][:10]}"
                if item["last_recalled_at"] else "never recalled"
            )
            lines.append(
                f"- `{item['topic']}#^{item['memory_id']}` "
                f"({last}, age ~{item['age_days']}d)"
            )
    return "\n".join(lines)


def carry_moves(memory_dir: Path | str, moved: dict[str, str]) -> bool:
    """Update topic paths in ``recall-usage.json`` after Topic files move."""
    if not moved:
        return False
    path = _path(memory_dir)
    if not path.is_file():
        return False
    renames = {
        _normalize_topic_path(old): _normalize_topic_path(new)
        for old, new in moved.items()
    }
    try:
        with _WRITE_LOCK:
            data = load(memory_dir)
            changed = False
            for entry in data["blocks"].values():
                old_topic = entry.get("topic", "")
                if old_topic in renames:
                    entry["topic"] = renames[old_topic]
                    changed = True
            new_topics: dict[str, dict[str, Any]] = {}
            for topic, entry in data["topics"].items():
                dest = renames.get(topic, topic)
                if dest != topic:
                    changed = True
                prev = new_topics.get(dest)
                if prev is None:
                    new_topics[dest] = dict(entry)
                else:
                    prev["hits"] = _safe_int(prev.get("hits")) + _safe_int(entry.get("hits"))
                    prev["citations"] = _safe_int(prev.get("citations")) + _safe_int(entry.get("citations"))
                    prev["last_recalled_at"] = max(
                        str(prev.get("last_recalled_at") or ""),
                        str(entry.get("last_recalled_at") or ""),
                    )
            if changed:
                data["topics"] = new_topics
                _save(memory_dir, data)
            return changed
    except Exception as exc:  # noqa: BLE001
        logger.debug("memory: recall usage move tracking skipped: %s", exc)
        return False


def prune_missing(memory_dir: Path | str) -> int:
    """Remove usage entries for blocks and topics no longer in ``topics/``."""
    root = Path(memory_dir)
    path = _path(root)
    if not path.is_file():
        return 0
    try:
        from ..markdown.parser import read_topic_tree

        topics_root = root / "topics"
        units = read_topic_tree(topics_root).units if topics_root.is_dir() else []
        live_blocks = {unit.memory_id for unit in units}
        live_topics = {
            f"topics/{p.relative_to(topics_root).as_posix()}"
            for p in (topics_root.rglob("*.md") if topics_root.is_dir() else ())
            if p.is_file()
        }
        with _WRITE_LOCK:
            data = load(root)
            removed = 0
            for bid in list(data["blocks"]):
                if bid not in live_blocks:
                    del data["blocks"][bid]
                    removed += 1
            for tpath in list(data["topics"]):
                if tpath not in live_topics:
                    del data["topics"][tpath]
                    removed += 1
            if removed:
                _save(root, data)
            return removed
    except Exception as exc:  # noqa: BLE001
        logger.debug("memory: recall usage prune skipped: %s", exc)
        return 0


__all__ = [
    "CITATION_WEIGHT",
    "DECAY_HALF_LIFE_DAYS",
    "HIDDEN_CITATION_RE",
    "HOT_MIN_UTILITY",
    "STALE_DAYS",
    "USAGE_FILE",
    "USAGE_SCHEMA_VERSION",
    "block_id_from_event",
    "block_utilities",
    "block_utility",
    "carry_moves",
    "classify_usage",
    "consume_hidden_citations",
    "extract_hidden_citations",
    "format_usage_guidance",
    "load",
    "prune_missing",
    "record_citations",
    "record_recalls",
    "strip_hidden_citations",
    "topic_activity",
    "topic_utilities",
]
