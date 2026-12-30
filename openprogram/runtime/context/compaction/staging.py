"""Branch-scoped CLM staging scratchpad, pending epoch commit signals, and lossless LCM archive helpers.

Zero schema migrations:
- Mid-epoch staged pins, notes, and prunes are persisted in ``record.sqlite``'s
  existing ``item`` table under ``space = "clm_stage"`` keyed by
  ``branch:<branch_id>@epoch:<epoch_anchor>`` (isolated across branches and
  epoch boundaries, cleared atomically when an epoch commits).
- On read and commit, staged items referencing off-branch, retracted, hidden,
  or hook-refused nodes are ignored so rewinds and branch switches never leak
  stale pins or prunes.
- :func:`search_archive` and :func:`expand_archive` provide lossless LCM zoom-in
  over immutable ``record.sqlite`` nodes and session spill files, resolving
  depth-0, depth-1, and depth-2 rolled-up epochs via
  :func:`openprogram.runtime.context.compaction.epoch.resolve_rollup_leaves`
  while strictly enforcing read-boundary checks, branch ancestry,
  non-retracted/non-hidden/non-refused guards, and ``memory_policy``.
- :func:`record_pending_epoch_commit` / :func:`consume_pending_epoch_commit`
  provide a thread-safe handoff bridge so Slice D's agent loop can switch to a
  self-committed epoch on the next round with zero extra LLM calls.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any

from openprogram.runtime.context.compaction.epoch import (
    MAX_PIN_LABEL_CHARS,
    EpochPayload,
    PinRequest,
    is_epoch_v2,
    resolve_rollup_leaves,
    strip_memory_context,
)
from openprogram.runtime.context.token_accounting.tokens import _text_tokens
from openprogram.state.authority import normalize_authority, refused_text
from openprogram.state.store.record import reading
from openprogram.state.store.session.nodes import MODEL_CALL, Call, call_as_read
from openprogram.state.store.session.reading.summaries import (
    active_summary_for_chain,
    is_summary,
    summary_covers_ids,
)
from openprogram.state.store.session.reading.visibility import render_path, render_spine
from openprogram.state.store.session.session_node_writer import SessionNodeWriter

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants & bounded caps
# ---------------------------------------------------------------------------

#: ``record.sqlite`` ``item.space`` for durable mid-epoch CLM staging manifests.
CLM_STAGE_SPACE = "clm_stage"
CLM_STAGE_SCHEMA_VERSION = 1

DEFAULT_BRANCH_ID = "main"
ROOT_EPOCH_ANCHOR = "root"

MAX_STAGED_PINS = 32
MAX_STAGED_NOTES = 64
MAX_NOTE_CHARS = 4_000
MAX_STAGED_PRUNES = 64
MAX_PRUNE_REASON_CHARS = 240
MAX_STAGE_BYTES = 64 * 1024

DEFAULT_SEARCH_LIMIT = 10
MAX_SEARCH_LIMIT = 50
DEFAULT_SEARCH_MAX_CHARS = 12_000
DEFAULT_SEARCH_MAX_TOKENS = 4_000
DEFAULT_EXPAND_MAX_CHARS = 16_000
DEFAULT_EXPAND_MAX_TOKENS = 5_000
MIN_ARCHIVE_MAX_CHARS = 256
MAX_ARCHIVE_MAX_CHARS = 40_000
_MAX_SPILL_READ_CHARS = 2 * 1024 * 1024
_SNIPPET_WINDOW_CHARS = 240

NOTE_SECTIONS = frozenset({
    "verified_facts",
    "ruled_out",
    "decisions",
    "constraints",
    "next",
    "general",
})

_SECTION_TITLES: dict[str, str] = {
    "verified_facts": "Verified Facts",
    "ruled_out": "Ruled Out (Do Not Retry)",
    "decisions": "Decisions",
    "constraints": "Constraints",
    "next": "Next Steps",
    "general": "Notes",
}

_SECTION_SLUG_RE = re.compile(r"[^a-z0-9_]+")
_TURNS_RANGE_RE = re.compile(r"^turns:\s*(-?\d+)(?:\s*-\s*(-?\d+))?\s*$", re.IGNORECASE)

_MEMORY_TOOL_NAMES = frozenset({
    "memory",
    "memory_read",
    "memory_search",
    "memory_get",
    "memory_list",
    "memory_inspect",
    "recall_memory",
    "read_memory",
    "search_memory",
})


class StageError(ValueError):
    """Raised when a staged scratchpad operation fails validation or exceeds caps."""


class ArchiveAccessError(PermissionError):
    """Raised when an archive read violates store/file read boundaries."""


# ---------------------------------------------------------------------------
# Dataclasses — staged scratchpad
# ---------------------------------------------------------------------------


def _optional_line_range(value: Any) -> tuple[int, int] | None:
    if value is None:
        return None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            start, end = int(value[0]), int(value[1])
        except (TypeError, ValueError) as exc:
            raise StageError("line_range must be a pair of integers [start, end]") from exc
        if start < 1 or end < start:
            raise StageError(f"invalid line_range [{start}, {end}]: must satisfy 1 <= start <= end")
        return (start, end)
    raise StageError("line_range must be a pair of integers [start, end]")


def _coerce_stored_line_range(value: Any) -> tuple[int, int] | None:
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            start, end = int(value[0]), int(value[1])
            if start >= 1 and end >= start:
                return (start, end)
        except (TypeError, ValueError):
            return None
    return None


def _normalize_section(section: str | None) -> str:
    raw = str(section or "").strip().lower()
    if not raw:
        return "general"
    slug = _SECTION_SLUG_RE.sub("_", raw).strip("_")[:32]
    if not slug:
        return "general"
    aliases = {
        "fact": "verified_facts",
        "facts": "verified_facts",
        "verified": "verified_facts",
        "ruled-out": "ruled_out",
        "ruledout": "ruled_out",
        "do_not_retry": "ruled_out",
        "decision": "decisions",
        "constraint": "constraints",
        "todo": "next",
        "next_step": "next",
        "next_steps": "next",
    }
    return aliases.get(slug, slug)


def _note_id_for(section: str, text: str) -> str:
    digest = hashlib.sha256(f"{section}\0{text}".encode("utf-8")).hexdigest()[:12]
    return f"note_{digest}"


@dataclass(frozen=True)
class StagedPin:
    """One verbatim pin request staged for the next epoch commit."""

    node_id: str
    label: str = ""
    line_range: tuple[int, int] | None = None
    added_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "node_id": self.node_id,
            "label": self.label,
            "added_at": float(self.added_at),
        }
        if self.line_range is not None:
            out["line_range"] = [self.line_range[0], self.line_range[1]]
        return out

    def to_pin_request(self) -> PinRequest:
        return PinRequest(node_id=self.node_id, label=self.label, line_range=self.line_range)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "StagedPin":
        return cls(
            node_id=str(raw.get("node_id") or "").strip(),
            label=str(raw.get("label") or "").strip()[:MAX_PIN_LABEL_CHARS],
            line_range=_coerce_stored_line_range(raw.get("line_range")),
            added_at=float(raw.get("added_at") or 0.0),
        )


@dataclass(frozen=True)
class StagedNote:
    """One working note staged mid-epoch for carry-forward into the next epoch."""

    note_id: str
    section: str
    text: str
    added_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "note_id": self.note_id,
            "section": self.section,
            "text": self.text,
            "added_at": float(self.added_at),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "StagedNote":
        section = _normalize_section(str(raw.get("section") or ""))
        text = str(raw.get("text") or "").strip()[:MAX_NOTE_CHARS]
        nid = str(raw.get("note_id") or "").strip() or _note_id_for(section, text)
        return cls(
            note_id=nid,
            section=section,
            text=text,
            added_at=float(raw.get("added_at") or 0.0),
        )


@dataclass(frozen=True)
class StagedPrune:
    """One node marked disposable on the next epoch compaction."""

    node_id: str
    reason: str = ""
    added_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "reason": self.reason,
            "added_at": float(self.added_at),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "StagedPrune":
        return cls(
            node_id=str(raw.get("node_id") or "").strip(),
            reason=str(raw.get("reason") or "").strip()[:MAX_PRUNE_REASON_CHARS],
            added_at=float(raw.get("added_at") or 0.0),
        )


@dataclass(frozen=True)
class StageManifest:
    """Branch- and epoch-scoped staged scratchpad stored in ``item(space='clm_stage')``."""

    branch_id: str = DEFAULT_BRANCH_ID
    epoch_anchor: str = ROOT_EPOCH_ANCHOR
    updated_at: float = 0.0
    pins: tuple[StagedPin, ...] = ()
    notes: tuple[StagedNote, ...] = ()
    prunes: tuple[StagedPrune, ...] = ()
    stale_dropped: int = 0

    @property
    def is_empty(self) -> bool:
        return not (self.pins or self.notes or self.prunes)

    def to_pin_requests(self) -> list[PinRequest]:
        return [pin.to_pin_request() for pin in self.pins if pin.node_id]

    def render_notes_markdown(self) -> str:
        """Render staged notes grouped deterministically by section for carry-forward."""
        if not self.notes:
            return ""
        by_section: dict[str, list[str]] = {}
        for note in self.notes:
            if not note.text:
                continue
            by_section.setdefault(note.section, []).append(note.text)
        if not by_section:
            return ""
        ordered_keys = [
            key
            for key in ("constraints", "verified_facts", "ruled_out", "decisions", "next", "general")
            if key in by_section
        ]
        for key in sorted(by_section):
            if key not in ordered_keys:
                ordered_keys.append(key)
        blocks: list[str] = []
        for sec in ordered_keys:
            heading = _SECTION_TITLES.get(sec, sec.replace("_", " ").title())
            items = "\n".join(f"- {line}" for line in by_section[sec])
            blocks.append(f"## {heading}\n{items}")
        return "\n\n".join(blocks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": CLM_STAGE_SCHEMA_VERSION,
            "branch_id": self.branch_id,
            "epoch_anchor": self.epoch_anchor,
            "updated_at": float(self.updated_at),
            "pins": [p.to_dict() for p in self.pins],
            "notes": [n.to_dict() for n in self.notes],
            "prunes": [r.to_dict() for r in self.prunes],
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, Any] | None,
        *,
        branch_id: str = DEFAULT_BRANCH_ID,
        epoch_anchor: str = ROOT_EPOCH_ANCHOR,
    ) -> "StageManifest":
        if not isinstance(raw, Mapping):
            return cls(branch_id=branch_id, epoch_anchor=epoch_anchor)
        pins = tuple(
            pin
            for item in (raw.get("pins") or ())
            if isinstance(item, Mapping) and (pin := StagedPin.from_dict(item)).node_id
        )
        notes = tuple(
            note
            for item in (raw.get("notes") or ())
            if isinstance(item, Mapping) and (note := StagedNote.from_dict(item)).text
        )
        prunes = tuple(
            prune
            for item in (raw.get("prunes") or ())
            if isinstance(item, Mapping) and (prune := StagedPrune.from_dict(item)).node_id
        )
        return cls(
            branch_id=str(raw.get("branch_id") or branch_id),
            epoch_anchor=str(raw.get("epoch_anchor") or epoch_anchor),
            updated_at=float(raw.get("updated_at") or 0.0),
            pins=pins,
            notes=notes,
            prunes=prunes,
        )


# ---------------------------------------------------------------------------
# Dataclasses — pending commit signal & lossless LCM archive results
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PendingEpochCommit:
    """Signal recorded after a successful ``commit_epoch`` for Slice D loop hot-swap."""

    session_id: str
    epoch_id: str
    branch_id: str
    head_id: str | None
    covers_ids: tuple[str, ...]
    epoch_seq: int
    tokens_before: int = 0
    tokens_after: int = 0
    tokens_saved: int = 0
    committed_at: float = 0.0


@dataclass(frozen=True)
class ArchiveSearchHit:
    """One match returned by :func:`search_archive`."""

    node_id: str
    turn_index: int
    role: str
    tool_name: str
    epoch_id: str
    snippet: str
    match_count: int = 1
    spilled: bool = False


@dataclass(frozen=True)
class ArchiveSearchResult:
    """Bounded result bundle returned by :func:`search_archive`."""

    session_id: str
    head_id: str | None
    query: str
    hits: tuple[ArchiveSearchHit, ...] = ()
    total_hits: int = 0
    truncated: bool = False
    error: str = ""


@dataclass(frozen=True)
class ArchiveExpandedItem:
    """One verbatim archived message or tool output from :func:`expand_archive`."""

    node_id: str
    turn_index: int
    role: str
    tool_name: str
    speaker_kind: str
    authority_tier: str
    content: str
    truncated: bool = False
    spilled: bool = False


@dataclass(frozen=True)
class ArchiveExpandResult:
    """Bounded lossless zoom-in result returned by :func:`expand_archive`."""

    session_id: str
    head_id: str | None
    target: str
    target_kind: str
    resolved_epoch_ids: tuple[str, ...] = ()
    items: tuple[ArchiveExpandedItem, ...] = ()
    total_items: int = 0
    offset: int = 0
    truncated: bool = False
    next_offset: int | None = None
    error: str = ""


# ---------------------------------------------------------------------------
# Thread-safe pending epoch commit signal store (Slice C -> Slice D handoff)
# ---------------------------------------------------------------------------

_PENDING_LOCK = threading.Lock()
_PENDING_COMMITS: OrderedDict[tuple[str, str], PendingEpochCommit] = OrderedDict()
_MAX_PENDING_COMMITS = 256


def record_pending_epoch_commit(commit: PendingEpochCommit) -> None:
    """Record a committed epoch signal so Slice D's loop can swap context on the next round."""
    key = (str(commit.session_id), str(commit.branch_id or DEFAULT_BRANCH_ID))
    with _PENDING_LOCK:
        _PENDING_COMMITS[key] = commit
        _PENDING_COMMITS.move_to_end(key)
        while len(_PENDING_COMMITS) > _MAX_PENDING_COMMITS:
            _PENDING_COMMITS.popitem(last=False)


def peek_pending_epoch_commit(
    session_id: str,
    branch_id: str | None = None,
) -> PendingEpochCommit | None:
    """Inspect a pending epoch commit without consuming it."""
    sid = str(session_id or "")
    if not sid:
        return None
    with _PENDING_LOCK:
        if branch_id is not None:
            return _PENDING_COMMITS.get((sid, str(branch_id or DEFAULT_BRANCH_ID)))
        for (k_sid, _k_branch), val in reversed(_PENDING_COMMITS.items()):
            if k_sid == sid:
                return val
    return None


def consume_pending_epoch_commit(
    session_id: str,
    branch_id: str | None = None,
) -> PendingEpochCommit | None:
    """Pop and return the pending epoch commit for ``(session_id, branch_id)`` if any."""
    sid = str(session_id or "")
    if not sid:
        return None
    with _PENDING_LOCK:
        if branch_id is not None:
            return _PENDING_COMMITS.pop((sid, str(branch_id or DEFAULT_BRANCH_ID)), None)
        for key in reversed(list(_PENDING_COMMITS.keys())):
            if key[0] == sid:
                return _PENDING_COMMITS.pop(key, None)
    return None


def clear_pending_epoch_commit(
    session_id: str,
    branch_id: str | None = None,
) -> None:
    """Remove any unconsumed pending commit signal(s) for ``session_id``."""
    sid = str(session_id or "")
    if not sid:
        return
    with _PENDING_LOCK:
        if branch_id is not None:
            _PENDING_COMMITS.pop((sid, str(branch_id or DEFAULT_BRANCH_ID)), None)
            return
        for key in [k for k in _PENDING_COMMITS if k[0] == sid]:
            _PENDING_COMMITS.pop(key, None)


# ---------------------------------------------------------------------------
# Store & branch/anchor resolution helpers
# ---------------------------------------------------------------------------


def _resolve_db(session_id: str, db: Any = None) -> Any:
    if db is not None:
        return db
    from openprogram.runtime.context import session_database

    return session_database.turn_store(session_id)


def _effective_memory_readable(memory_readable: bool | None) -> bool:
    if memory_readable is not None:
        return bool(memory_readable)
    from openprogram.runtime.context.scope import memory_readable as _scope_memory_readable

    return bool(_scope_memory_readable())


def _effective_branch_memory_readable(
    graph: Any,
    head_id: str | None,
    explicit: bool | None,
    *,
    on_chain_summaries: Sequence[Call] | None = None,
) -> bool:
    """Enforce memory-off isolation if scope, active epoch, or head turn forbids memory reads."""
    if explicit is not None:
        return bool(explicit)
    if not _effective_memory_readable(None):
        return False
    active_summary: Call | None = None
    if on_chain_summaries is not None:
        if on_chain_summaries:
            active_summary = max(on_chain_summaries, key=lambda n: n.seq)
    elif graph is not None and head_id and head_id in graph.nodes:
        active_summary = active_summary_for_chain(graph, render_spine(graph, head_id))
    if active_summary is not None:
        mp = (active_summary.metadata or {}).get("memory_policy")
        if isinstance(mp, Mapping) and mp.get("mode") == "off":
            return False
    if graph is not None and head_id and head_id in graph.nodes:
        mp = (graph.nodes[head_id].metadata or {}).get("memory_policy")
        if isinstance(mp, Mapping) and mp.get("mode") == "off":
            return False
    return True


def stage_key(branch_id: str | None = None, *, epoch_anchor: str | None = None) -> str:
    """Canonical ``item.key`` inside ``space='clm_stage'`` for a branch and epoch anchor."""
    branch = str(branch_id or DEFAULT_BRANCH_ID).strip() or DEFAULT_BRANCH_ID
    anchor = str(epoch_anchor or ROOT_EPOCH_ANCHOR).strip() or ROOT_EPOCH_ANCHOR
    return f"branch:{branch}@epoch:{anchor}"


def _branch_key_prefix(branch_id: str | None) -> str:
    branch = str(branch_id or DEFAULT_BRANCH_ID).strip() or DEFAULT_BRANCH_ID
    return f"branch:{branch}@epoch:"


def resolve_branch_and_anchor(
    db: Any,
    session_id: str,
    *,
    branch_id: str | None = None,
    head_id: str | None = None,
    epoch_anchor: str | None = None,
    graph: Any = None,
) -> tuple[str, str | None, str, Any]:
    """Resolve ``(branch_id, head_id, epoch_anchor, graph)`` for ``session_id``."""
    sess = db.get_session(session_id) or {}
    resolved_head = head_id or sess.get("head_id") or None
    resolved_branch = (branch_id or "").strip()
    if not resolved_branch:
        if resolved_head and sess.get("head_id") and resolved_head != sess.get("head_id"):
            # Try matching a recorded branch whose tip is ``resolved_head``.
            try:
                for entry in db.list_branches(session_id) or ():
                    if entry.get("head_msg_id") == resolved_head and entry.get("id"):
                        resolved_branch = str(entry["id"])
                        break
            except Exception:
                _log.debug("could not list branches to match head %s", resolved_head, exc_info=True)
        if not resolved_branch:
            resolved_branch = str(sess.get("active_branch_id") or DEFAULT_BRANCH_ID).strip() or DEFAULT_BRANCH_ID

    loaded_graph = graph
    if loaded_graph is None and (epoch_anchor is None or resolved_head is not None):
        try:
            loaded_graph = SessionNodeWriter(db, session_id).load()
        except Exception:
            _log.debug("could not load session graph for %s", session_id, exc_info=True)
            loaded_graph = None

    resolved_anchor = (epoch_anchor or "").strip()
    if not resolved_anchor:
        active_sum: Call | None = None
        if loaded_graph is not None and resolved_head and resolved_head in loaded_graph.nodes:
            spine = render_spine(loaded_graph, resolved_head)
            active_sum = active_summary_for_chain(loaded_graph, spine)
        resolved_anchor = active_sum.id if active_sum is not None else ROOT_EPOCH_ANCHOR

    return resolved_branch, resolved_head, resolved_anchor, loaded_graph


def _read_stage_item(db: Any, session_id: str, key: str) -> Any:
    return db.read_index(
        session_id,
        lambda conv: conv.ask(lambda conn: reading.item(conn, CLM_STAGE_SPACE, key)),
    )


def _mutate_stage_item(
    db: Any,
    session_id: str,
    key: str,
    mutator: Callable[[Any], Any],
) -> Any:
    with db._opened_for_write(session_id) as pair:  # noqa: SLF001
        if pair is None:
            raise StageError(f"Session {session_id!r} not found.")
        conv = pair[0]
        with conv.writing() as w:
            return w.change(CLM_STAGE_SPACE, key, mutator)


def _validate_manifest_bytes(raw_dict: Mapping[str, Any]) -> None:
    encoded = json.dumps(raw_dict, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_STAGE_BYTES:
        raise StageError(
            f"Staged scratchpad exceeds {MAX_STAGE_BYTES} byte limit ({len(encoded)} bytes); "
            "unpin or commit_epoch first."
        )


def _is_memory_tool_node(node: Call) -> bool:
    if not node.is_code():
        return False
    seen = call_as_read(node)
    name = ((seen[0] if seen is not None else node.name) or "").strip().lower()
    if name in _MEMORY_TOOL_NAMES or name.startswith("memory_"):
        return True
    md = node.metadata or {}
    return bool(md.get("memory_recall"))


def _allowed_chain_node_ids(graph: Any, head_id: str | None) -> set[str]:
    """Return every visible, non-retracted, non-summary node ID on ``head_id``'s chain."""
    if graph is None or not head_id or head_id not in graph.nodes:
        return set()
    retracted = set(getattr(graph, "retracted", ()) or ())
    allowed: set[str] = set()
    for nid in render_path(graph, head_id):
        if not nid or nid == "ROOT" or nid in retracted:
            continue
        node = graph.nodes.get(nid)
        if node is None:
            continue
        md = node.metadata or {}
        if md.get("retracted") or md.get("expose") == "hidden" or md.get("compaction"):
            continue
        if is_summary(node) or refused_text(md):
            continue
        allowed.add(nid)
    return allowed


def _validate_stage_node(
    graph: Any,
    head_id: str | None,
    node_id: str,
    *,
    for_pin: bool,
    line_range: tuple[int, int] | None = None,
    memory_readable: bool = True,
) -> None:
    nid = str(node_id or "").strip()
    if not nid:
        raise StageError("node_id is required.")
    if nid == "ROOT":
        raise StageError("Cannot stage ROOT node.")
    if graph is None or not head_id or head_id not in graph.nodes:
        raise StageError(f"Cannot verify node {nid!r}: session branch has no active history.")
    retracted = set(getattr(graph, "retracted", ()) or ())
    if nid in retracted:
        raise StageError(f"Node {nid!r} was retracted and cannot be staged.")
    node = graph.nodes.get(nid)
    if node is None:
        raise StageError(f"Node {nid!r} not found in session.")
    md = node.metadata or {}
    if md.get("retracted"):
        raise StageError(f"Node {nid!r} was retracted and cannot be staged.")
    if is_summary(node) or md.get("compaction"):
        raise StageError(f"Summary node {nid!r} cannot be staged.")
    if md.get("expose") == "hidden":
        raise StageError(f"Hidden node {nid!r} cannot be staged.")
    if refused_text(md):
        raise StageError(f"Hook-refused node {nid!r} cannot be staged.")
    on_chain = set(render_path(graph, head_id))
    if nid not in on_chain:
        raise StageError(f"Node {nid!r} is not on the active branch chain.")
    if for_pin:
        if not memory_readable and _is_memory_tool_node(node):
            raise StageError(f"Memory tool node {nid!r} cannot be pinned while memory is off.")
        if line_range is not None:
            text = _immutable_node_text(node)
            if not memory_readable:
                text = strip_memory_context(text)
            lines = text.splitlines()
            start, _end = line_range
            if (lines and start > len(lines)) or (not lines and start > 1):
                raise StageError(
                    f"line_range [{line_range[0]}, {line_range[1]}] is out of bounds for node {nid!r} "
                    f"({len(lines)} lines)."
                )


def _filter_manifest_to_chain(
    manifest: StageManifest,
    graph: Any,
    head_id: str | None,
    *,
    memory_readable: bool = True,
) -> StageManifest:
    """Drop staged pins/prunes whose nodes are off-branch, retracted, hidden, or disallowed."""
    if graph is None or not head_id or head_id not in graph.nodes:
        # No active history on this head: any node-bound pin/prune is stale.
        dropped = len(manifest.pins) + len(manifest.prunes)
        if not dropped and memory_readable:
            return manifest
        notes = (
            manifest.notes
            if memory_readable
            else tuple(
                StagedNote(
                    note_id=n.note_id,
                    section=n.section,
                    text=strip_memory_context(n.text),
                    added_at=n.added_at,
                )
                for n in manifest.notes
                if strip_memory_context(n.text)
            )
        )
        return StageManifest(
            branch_id=manifest.branch_id,
            epoch_anchor=manifest.epoch_anchor,
            updated_at=manifest.updated_at,
            pins=(),
            notes=notes,
            prunes=(),
            stale_dropped=dropped,
        )

    allowed = _allowed_chain_node_ids(graph, head_id)
    kept_pins: list[StagedPin] = []
    kept_prunes: list[StagedPrune] = []
    dropped = 0
    for pin in manifest.pins:
        if pin.node_id not in allowed:
            dropped += 1
            continue
        node = graph.nodes.get(pin.node_id)
        if not memory_readable and node is not None and _is_memory_tool_node(node):
            dropped += 1
            continue
        kept_pins.append(pin)
    for prune in manifest.prunes:
        if prune.node_id not in allowed:
            dropped += 1
            continue
        kept_prunes.append(prune)

    notes = manifest.notes
    if not memory_readable:
        cleaned_notes: list[StagedNote] = []
        for n in manifest.notes:
            cleaned = strip_memory_context(n.text)
            if cleaned:
                cleaned_notes.append(
                    StagedNote(
                        note_id=n.note_id,
                        section=n.section,
                        text=cleaned,
                        added_at=n.added_at,
                    )
                )
        notes = tuple(cleaned_notes)

    return StageManifest(
        branch_id=manifest.branch_id,
        epoch_anchor=manifest.epoch_anchor,
        updated_at=manifest.updated_at,
        pins=tuple(kept_pins),
        notes=notes,
        prunes=tuple(kept_prunes),
        stale_dropped=dropped,
    )


# ---------------------------------------------------------------------------
# Public staging operations
# ---------------------------------------------------------------------------


def get_stage(
    session_id: str,
    *,
    branch_id: str | None = None,
    head_id: str | None = None,
    epoch_anchor: str | None = None,
    filter_to_chain: bool = True,
    memory_readable: bool | None = None,
    graph: Any = None,
    db: Any = None,
) -> StageManifest:
    """Read the staged scratchpad for ``(session_id, branch_id, epoch_anchor)``.

    When ``filter_to_chain=True`` (default), stale pins/prunes for off-branch,
    retracted, hidden, or hook-refused nodes are ignored without mutating disk.
    """
    store = _resolve_db(session_id, db)
    resolved_branch, resolved_head, resolved_anchor, loaded_graph = resolve_branch_and_anchor(
        store,
        session_id,
        branch_id=branch_id,
        head_id=head_id,
        epoch_anchor=epoch_anchor,
        graph=graph,
    )
    key = stage_key(resolved_branch, epoch_anchor=resolved_anchor)
    raw = _read_stage_item(store, session_id, key)
    manifest = StageManifest.from_dict(raw, branch_id=resolved_branch, epoch_anchor=resolved_anchor)
    if filter_to_chain:
        mem_ok = _effective_branch_memory_readable(loaded_graph, resolved_head, memory_readable)
        return _filter_manifest_to_chain(manifest, loaded_graph, resolved_head, memory_readable=mem_ok)
    return manifest


def stage_pin(
    session_id: str,
    node_id: str,
    *,
    label: str = "",
    line_range: Sequence[int] | None = None,
    branch_id: str | None = None,
    head_id: str | None = None,
    epoch_anchor: str | None = None,
    memory_readable: bool | None = None,
    db: Any = None,
) -> StageManifest:
    """Durably stage a verbatim pin request in ``item(space='clm_stage')``."""
    store = _resolve_db(session_id, db)
    parsed_range = _optional_line_range(line_range)
    clean_label = str(label or "").strip()[:MAX_PIN_LABEL_CHARS]
    nid = str(node_id or "").strip()

    resolved_branch, resolved_head, resolved_anchor, loaded_graph = resolve_branch_and_anchor(
        store, session_id, branch_id=branch_id, head_id=head_id, epoch_anchor=epoch_anchor,
    )
    mem_ok = _effective_branch_memory_readable(loaded_graph, resolved_head, memory_readable)
    _validate_stage_node(
        loaded_graph,
        resolved_head,
        nid,
        for_pin=True,
        line_range=parsed_range,
        memory_readable=mem_ok,
    )

    key = stage_key(resolved_branch, epoch_anchor=resolved_anchor)
    now_ts = time.time()

    def _mutate(existing: Any) -> dict[str, Any]:
        cur = StageManifest.from_dict(existing, branch_id=resolved_branch, epoch_anchor=resolved_anchor)
        pins = list(cur.pins)
        replaced = False
        for idx, pin in enumerate(pins):
            if pin.node_id == nid and pin.line_range == parsed_range:
                pins[idx] = StagedPin(
                    node_id=nid,
                    label=clean_label or pin.label,
                    line_range=parsed_range,
                    added_at=now_ts,
                )
                replaced = True
                break
        if not replaced:
            if len(pins) >= MAX_STAGED_PINS:
                raise StageError(
                    f"Staged pin cap reached ({MAX_STAGED_PINS}); unpin an item or commit_epoch first."
                )
            pins.append(StagedPin(node_id=nid, label=clean_label, line_range=parsed_range, added_at=now_ts))
        updated = StageManifest(
            branch_id=resolved_branch,
            epoch_anchor=resolved_anchor,
            updated_at=now_ts,
            pins=tuple(pins),
            notes=cur.notes,
            prunes=cur.prunes,
        )
        raw_out = updated.to_dict()
        _validate_manifest_bytes(raw_out)
        return raw_out

    stored = _mutate_stage_item(store, session_id, key, _mutate)
    return _filter_manifest_to_chain(
        StageManifest.from_dict(stored, branch_id=resolved_branch, epoch_anchor=resolved_anchor),
        loaded_graph,
        resolved_head,
        memory_readable=mem_ok,
    )


def unstage_pin(
    session_id: str,
    node_id: str,
    *,
    line_range: Sequence[int] | None = None,
    branch_id: str | None = None,
    head_id: str | None = None,
    epoch_anchor: str | None = None,
    memory_readable: bool | None = None,
    db: Any = None,
) -> tuple[StageManifest, int]:
    """Remove staged pin(s) matching ``node_id`` (and optional ``line_range``)."""
    store = _resolve_db(session_id, db)
    nid = str(node_id or "").strip()
    if not nid:
        raise StageError("node_id is required.")
    parsed_range = _optional_line_range(line_range)
    resolved_branch, resolved_head, resolved_anchor, loaded_graph = resolve_branch_and_anchor(
        store, session_id, branch_id=branch_id, head_id=head_id, epoch_anchor=epoch_anchor,
    )
    key = stage_key(resolved_branch, epoch_anchor=resolved_anchor)
    removed = [0]

    def _mutate(existing: Any) -> dict[str, Any] | None:
        if not isinstance(existing, Mapping):
            removed[0] = 0
            return None
        cur = StageManifest.from_dict(existing, branch_id=resolved_branch, epoch_anchor=resolved_anchor)
        kept = [
            pin
            for pin in cur.pins
            if not (
                pin.node_id == nid
                and (parsed_range is None or pin.line_range == parsed_range)
            )
        ]
        removed[0] = len(cur.pins) - len(kept)
        updated = StageManifest(
            branch_id=resolved_branch,
            epoch_anchor=resolved_anchor,
            updated_at=time.time(),
            pins=tuple(kept),
            notes=cur.notes,
            prunes=cur.prunes,
        )
        return None if updated.is_empty else updated.to_dict()

    stored = _mutate_stage_item(store, session_id, key, _mutate)
    manifest = StageManifest.from_dict(stored, branch_id=resolved_branch, epoch_anchor=resolved_anchor)
    mem_ok = _effective_branch_memory_readable(loaded_graph, resolved_head, memory_readable)
    return (
        _filter_manifest_to_chain(
            manifest, loaded_graph, resolved_head, memory_readable=mem_ok,
        ),
        removed[0],
    )


def stage_note(
    session_id: str,
    text: str,
    *,
    section: str = "general",
    branch_id: str | None = None,
    head_id: str | None = None,
    epoch_anchor: str | None = None,
    memory_readable: bool | None = None,
    db: Any = None,
) -> StageManifest:
    """Durably stage a working note in ``item(space='clm_stage')``."""
    store = _resolve_db(session_id, db)
    resolved_branch, resolved_head, resolved_anchor, loaded_graph = resolve_branch_and_anchor(
        store, session_id, branch_id=branch_id, head_id=head_id, epoch_anchor=epoch_anchor,
    )
    mem_ok = _effective_branch_memory_readable(loaded_graph, resolved_head, memory_readable)
    body = str(text or "").strip()
    if not mem_ok:
        body = strip_memory_context(body)
    if not body:
        raise StageError("note text must be non-empty.")
    if len(body) > MAX_NOTE_CHARS:
        raise StageError(f"note text exceeds {MAX_NOTE_CHARS} chars ({len(body)} chars).")
    norm_section = _normalize_section(section)
    note_id = _note_id_for(norm_section, body)
    key = stage_key(resolved_branch, epoch_anchor=resolved_anchor)
    now_ts = time.time()

    def _mutate(existing: Any) -> dict[str, Any]:
        cur = StageManifest.from_dict(existing, branch_id=resolved_branch, epoch_anchor=resolved_anchor)
        notes = list(cur.notes)
        for idx, note in enumerate(notes):
            if note.note_id == note_id:
                notes[idx] = StagedNote(note_id=note_id, section=norm_section, text=body, added_at=now_ts)
                break
        else:
            if len(notes) >= MAX_STAGED_NOTES:
                raise StageError(
                    f"Staged note cap reached ({MAX_STAGED_NOTES}); commit_epoch before adding more notes."
                )
            notes.append(StagedNote(note_id=note_id, section=norm_section, text=body, added_at=now_ts))
        updated = StageManifest(
            branch_id=resolved_branch,
            epoch_anchor=resolved_anchor,
            updated_at=now_ts,
            pins=cur.pins,
            notes=tuple(notes),
            prunes=cur.prunes,
        )
        raw_out = updated.to_dict()
        _validate_manifest_bytes(raw_out)
        return raw_out

    stored = _mutate_stage_item(store, session_id, key, _mutate)
    return _filter_manifest_to_chain(
        StageManifest.from_dict(stored, branch_id=resolved_branch, epoch_anchor=resolved_anchor),
        loaded_graph,
        resolved_head,
        memory_readable=mem_ok,
    )


def stage_prune(
    session_id: str,
    node_id: str,
    *,
    reason: str = "",
    branch_id: str | None = None,
    head_id: str | None = None,
    epoch_anchor: str | None = None,
    memory_readable: bool | None = None,
    db: Any = None,
) -> StageManifest:
    """Durably mark an on-branch node as disposable for the next epoch compaction."""
    store = _resolve_db(session_id, db)
    nid = str(node_id or "").strip()
    clean_reason = str(reason or "").strip()[:MAX_PRUNE_REASON_CHARS]

    resolved_branch, resolved_head, resolved_anchor, loaded_graph = resolve_branch_and_anchor(
        store, session_id, branch_id=branch_id, head_id=head_id, epoch_anchor=epoch_anchor,
    )
    _validate_stage_node(loaded_graph, resolved_head, nid, for_pin=False)

    key = stage_key(resolved_branch, epoch_anchor=resolved_anchor)
    now_ts = time.time()

    def _mutate(existing: Any) -> dict[str, Any]:
        cur = StageManifest.from_dict(existing, branch_id=resolved_branch, epoch_anchor=resolved_anchor)
        prunes = list(cur.prunes)
        for idx, prune in enumerate(prunes):
            if prune.node_id == nid:
                prunes[idx] = StagedPrune(
                    node_id=nid,
                    reason=clean_reason or prune.reason,
                    added_at=now_ts,
                )
                break
        else:
            if len(prunes) >= MAX_STAGED_PRUNES:
                raise StageError(
                    f"Staged prune cap reached ({MAX_STAGED_PRUNES}); commit_epoch first."
                )
            prunes.append(StagedPrune(node_id=nid, reason=clean_reason, added_at=now_ts))
        updated = StageManifest(
            branch_id=resolved_branch,
            epoch_anchor=resolved_anchor,
            updated_at=now_ts,
            pins=cur.pins,
            notes=cur.notes,
            prunes=tuple(prunes),
        )
        raw_out = updated.to_dict()
        _validate_manifest_bytes(raw_out)
        return raw_out

    stored = _mutate_stage_item(store, session_id, key, _mutate)
    mem_ok = _effective_branch_memory_readable(loaded_graph, resolved_head, memory_readable)
    return _filter_manifest_to_chain(
        StageManifest.from_dict(stored, branch_id=resolved_branch, epoch_anchor=resolved_anchor),
        loaded_graph,
        resolved_head,
        memory_readable=mem_ok,
    )


def clear_stage(
    session_id: str,
    *,
    branch_id: str | None = None,
    head_id: str | None = None,
    epoch_anchor: str | None = None,
    all_anchors_for_branch: bool = False,
    db: Any = None,
) -> bool:
    """Atomically clear staged CLM scratchpad entry/entries in ``item(space='clm_stage')``."""
    store = _resolve_db(session_id, db)
    resolved_branch, _resolved_head, resolved_anchor, _graph = resolve_branch_and_anchor(
        store, session_id, branch_id=branch_id, head_id=head_id, epoch_anchor=epoch_anchor,
    )
    cleared = False
    with store._opened_for_write(session_id) as pair:  # noqa: SLF001
        if pair is None:
            return False
        conv = pair[0]
        with conv.writing() as w:
            if all_anchors_for_branch:
                prefix = _branch_key_prefix(resolved_branch)
                existing = reading.items(w._db, CLM_STAGE_SPACE, prefix)  # noqa: SLF001
                for k in existing:
                    w.put(CLM_STAGE_SPACE, k, None)
                    cleared = True
            else:
                key = stage_key(resolved_branch, epoch_anchor=resolved_anchor)
                if w.get(CLM_STAGE_SPACE, key) is not None:
                    w.put(CLM_STAGE_SPACE, key, None)
                    cleared = True
    return cleared


# ---------------------------------------------------------------------------
# Lossless LCM archive helpers (search_archive, expand_archive)
# ---------------------------------------------------------------------------


def _immutable_node_text(node: Call) -> str:
    """Read verbatim text from an immutable DAG node (never model_input / turn_context)."""
    md = node.metadata or {}
    if node.is_user():
        raw = node.output
    elif node.is_code():
        if MODEL_CALL in md:
            seen = call_as_read(node)
            raw = seen[2] if seen is not None else ""
        else:
            raw = node.output
    else:
        raw = node.output
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    try:
        return json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(raw)


def _spill_candidate_paths(md: Mapping[str, Any]) -> list[str]:
    """Return candidate full-output spill paths from ``details.output.full_path`` and ``spilled.path``."""
    paths: list[str] = []
    if not isinstance(md, Mapping):
        return paths
    details = md.get("details")
    if isinstance(details, Mapping):
        output = details.get("output")
        if isinstance(output, Mapping):
            fp = output.get("full_path")
            if isinstance(fp, str) and fp.strip() and fp.strip() not in paths:
                paths.append(fp.strip())
    spilled = md.get("spilled")
    if isinstance(spilled, Mapping):
        sp = spilled.get("path")
        if isinstance(sp, str) and sp.strip() and sp.strip() not in paths:
            paths.append(sp.strip())
    return paths


def _node_full_text(
    node: Call,
    *,
    session_dir: Path | None,
    memory_readable: bool,
) -> tuple[str, bool]:
    """Return ``(full_text, from_spill_file)`` for ``node``, honoring spill files & memory_policy."""
    md = node.metadata or {}
    from_spill = False
    text = ""
    if session_dir is not None:
        files_root = (session_dir / "files").resolve()
        for raw_path in _spill_candidate_paths(md):
            try:
                candidate = Path(raw_path).resolve()
                if candidate.is_relative_to(files_root) and candidate.is_file():
                    from openprogram.state.facts import host as host_facts

                    if not host_facts.read_violation(str(candidate)):
                        with candidate.open(encoding="utf-8", errors="replace") as stream:
                            text = stream.read(_MAX_SPILL_READ_CHARS)
                        from_spill = True
                        break
            except OSError:
                _log.debug("could not read spill file for node %s", node.id, exc_info=True)
    if not from_spill:
        text = _immutable_node_text(node)
    if not memory_readable:
        text = strip_memory_context(text)
    return text, from_spill


def _role_and_provenance(node: Call) -> tuple[str, str, str, str]:
    """Return ``(display_role, tool_name, speaker_kind, authority_tier)``."""
    md = node.metadata or {}
    tool_name = ""
    if node.is_user():
        role = "user"
    elif node.is_code():
        role = "tool"
        seen = call_as_read(node)
        tool_name = (seen[0] if seen is not None else node.name) or ""
    else:
        role = "assistant"
    auth = normalize_authority(md)
    if auth:
        return role, tool_name, auth["speaker_kind"], auth["authority_tier"]
    if node.is_code():
        return role, tool_name, "tool", "untrusted"
    if node.is_llm():
        return role, tool_name, "assistant", "untrusted"
    return role, tool_name, "unknown", "untrusted"


def _effective_archive_memory_readable(
    graph: Any,
    head_id: str | None,
    on_chain_summaries: Sequence[Call],
    explicit: bool | None,
) -> bool:
    """Enforce memory-off isolation if scope, active epoch, or tip turn forbids memory reads."""
    return _effective_branch_memory_readable(
        graph, head_id, explicit, on_chain_summaries=on_chain_summaries,
    )


def _check_archive_read_boundary(store: Any, session_id: str) -> str | None:
    from openprogram.state.store.session.reading.transcript import session_read_violation

    try:
        return session_read_violation(store, session_id)
    except Exception:
        _log.debug("session_read_violation check skipped for %s", session_id, exc_info=True)
        return None


def _session_dir_path(store: Any, session_id: str) -> Path | None:
    fn = getattr(store, "_session_dir", None)
    if not callable(fn):
        return None
    try:
        folder = fn(session_id)
        return Path(folder) if folder is not None else None
    except Exception:
        return None


def _collect_branch_archive_context(
    graph: Any,
    head_id: str | None,
) -> tuple[
    list[str],
    dict[str, int],
    dict[str, list[str]],
    dict[str, Call],
    dict[str, str],
]:
    """Build branch-scoped spine, turn indices, child tool map, on-chain summaries, and owning leaf epoch map."""
    if graph is None or not head_id or head_id not in graph.nodes:
        return [], {}, {}, {}, {}

    retracted = set(getattr(graph, "retracted", ()) or ())
    raw_spine = [
        nid
        for nid in render_spine(graph, head_id)
        if nid and nid != "ROOT" and nid not in retracted
    ]
    spine: list[str] = []
    for nid in raw_spine:
        node = graph.nodes.get(nid)
        if node is None:
            continue
        md = node.metadata or {}
        if md.get("retracted") or md.get("expose") == "hidden" or is_summary(node) or md.get("compaction"):
            continue
        spine.append(nid)

    spine_pos = {nid: idx for idx, nid in enumerate(spine)}
    turn_index = {nid: idx + 1 for idx, nid in enumerate(spine)}

    # Group visible on-chain tool calls under their caller turn in render_path order.
    calls_by_caller: dict[str, list[str]] = {}
    for nid in render_path(graph, head_id):
        if nid in retracted or nid == "ROOT":
            continue
        node = graph.nodes.get(nid)
        if node is None or not node.is_code():
            continue
        md = node.metadata or {}
        if md.get("retracted") or md.get("expose") == "hidden" or refused_text(md):
            continue
        caller = node.caller or ""
        if caller in spine_pos:
            calls_by_caller.setdefault(caller, []).append(nid)

    # Collect all summaries whose covers_ids lie wholly on this branch chain.
    on_chain_summaries: dict[str, Call] = {}
    for s in graph.summaries():
        if s.id in retracted or (s.metadata or {}).get("retracted"):
            continue
        covers = summary_covers_ids(s)
        if not covers:
            continue
        valid_covers = [cid for cid in covers if cid != s.id and cid in graph.nodes]
        if valid_covers and all(cid in spine_pos for cid in valid_covers):
            on_chain_summaries[s.id] = s

    # Map each spine node to the OLDEST on-chain epoch that first covered it (its owning leaf epoch).
    node_owning_epoch: dict[str, str] = {}
    for s in sorted(on_chain_summaries.values(), key=lambda n: n.seq):
        for cid in summary_covers_ids(s) or ():
            if cid in spine_pos and cid not in node_owning_epoch:
                node_owning_epoch[cid] = s.id

    return spine, turn_index, calls_by_caller, on_chain_summaries, node_owning_epoch


def _resolve_epoch_to_leaf_ids(
    on_chain_summaries: Mapping[str, Call],
    target_epoch_id: str,
) -> tuple[list[str], str]:
    """Resolve a leaf epoch ID or depth-1/depth-2 rollup ID to ordered on-chain leaf epoch IDs.

    Returns ``(leaf_ids, target_kind)`` where ``target_kind`` is ``"epoch"`` or ``"rollup"``.
    """
    target = str(target_epoch_id or "").strip()
    if not target:
        return [], "epoch"
    if target in on_chain_summaries:
        return [target], "epoch"

    # Walk on-chain v2 epochs (newest first) using epoch.resolve_rollup_leaves.
    ordered_v2 = [
        s
        for s in sorted(on_chain_summaries.values(), key=lambda n: n.seq, reverse=True)
        if is_epoch_v2(s)
    ]
    if not ordered_v2:
        return [], "epoch"

    def _expand_id(cur_id: str, visited: set[str]) -> list[str]:
        if cur_id in visited:
            return []
        visited.add(cur_id)
        if cur_id in on_chain_summaries:
            return [cur_id]
        for ep in ordered_v2:
            payload = EpochPayload.from_node(ep)
            if not payload.epoch_index:
                continue
            resolved = resolve_rollup_leaves(payload.epoch_index, cur_id)
            if not resolved:
                continue
            # If resolve_rollup_leaves returned [cur_id] itself (an intermediate child_epoch_id),
            # keep scanning earlier epochs where cur_id was a top-level entry with its own leaves.
            if resolved == [cur_id]:
                continue
            leaves: list[str] = []
            for item in resolved:
                for leaf in _expand_id(item, visited):
                    if leaf not in leaves:
                        leaves.append(leaf)
            if leaves:
                return leaves
        return []

    resolved_leaves = _expand_id(target, set())
    if not resolved_leaves:
        return [], "epoch"
    resolved_leaves.sort(key=lambda lid: on_chain_summaries[lid].seq)
    return resolved_leaves, "rollup"


def _epoch_delta_spine_ids(
    leaf_ids: Sequence[str],
    on_chain_summaries: Mapping[str, Call],
    spine_pos: Mapping[str, int],
) -> list[str]:
    """Return ordered raw spine node IDs owned by ``leaf_ids`` without duplicating parent epochs."""
    selected: set[str] = set()
    for lid in leaf_ids:
        leaf = on_chain_summaries.get(lid)
        if leaf is None:
            continue
        leaf_covers = [cid for cid in (summary_covers_ids(leaf) or ()) if cid in spine_pos]
        if not leaf_covers:
            continue
        parent_covers: set[str] = set()
        if is_epoch_v2(leaf):
            parent_id = EpochPayload.from_node(leaf).parent_epoch_id
            if parent_id and parent_id in on_chain_summaries:
                parent_covers = set(summary_covers_ids(on_chain_summaries[parent_id]) or ())
        if parent_covers and parent_covers < set(leaf_covers):
            delta = [cid for cid in leaf_covers if cid not in parent_covers]
        else:
            delta = leaf_covers
        selected.update(delta)
    return sorted(selected, key=lambda cid: spine_pos[cid])


def _resolve_span_node_ids(
    on_chain_summaries: Mapping[str, Call],
    spine: Sequence[str],
    spine_pos: Mapping[str, int],
    span_id: str,
) -> tuple[list[str], tuple[str, ...]]:
    """Find ``span_id`` in on-chain v2 epochs and resolve its covered spine nodes."""
    needle = str(span_id or "").strip()
    if not needle:
        return [], ()
    for ep in sorted(on_chain_summaries.values(), key=lambda n: n.seq, reverse=True):
        if not is_epoch_v2(ep):
            continue
        payload = EpochPayload.from_node(ep)
        for span in payload.spans:
            if span.span_id != needle:
                continue
            if span.first_node_id in spine_pos and span.last_node_id in spine_pos:
                lo = min(spine_pos[span.first_node_id], spine_pos[span.last_node_id])
                hi = max(spine_pos[span.first_node_id], spine_pos[span.last_node_id])
                return list(spine[lo : hi + 1]), (ep.id,)
            if span.turn_range[0] >= 1 and span.turn_range[1] >= span.turn_range[0]:
                lo = max(0, span.turn_range[0] - 1)
                hi = min(len(spine), span.turn_range[1])
                return list(spine[lo:hi]), (ep.id,)
            return _epoch_delta_spine_ids([ep.id], on_chain_summaries, spine_pos), (ep.id,)
    return [], ()


def _match_text_and_snippet(text: str, query: str) -> tuple[int, str]:
    """Return ``(match_count, bounded_snippet)`` for case-insensitive phrase or multi-term match."""
    if not text or not query:
        return 0, ""
    lowered = text.casefold()
    q_lower = query.casefold()
    pos = lowered.find(q_lower)
    if pos >= 0:
        count = lowered.count(q_lower)
        match_len = len(query)
    else:
        terms = [t for t in re.split(r"\s+", q_lower) if t]
        if len(terms) < 2 or not all(term in lowered for term in terms):
            return 0, ""
        positions = [lowered.find(term) for term in terms]
        pos = min(positions)
        count = sum(lowered.count(term) for term in terms)
        match_len = max(len(t) for t in terms)

    half = max(40, (_SNIPPET_WINDOW_CHARS - match_len) // 2)
    start = max(0, pos - half)
    end = min(len(text), pos + match_len + half)
    snippet = text[start:end].replace("\r\n", "\n").strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet = snippet + "…"
    return count, snippet


def _consume_archive_rows(nodes: Sequence[Call]) -> None:
    """Propagate memory-policy source restriction when reading archived nodes in a turn."""
    if not nodes:
        return
    try:
        from openprogram.state.memory.policy import consume_sources

        rows = [
            {"id": n.id, **(n.metadata or {})}
            for n in nodes
            if isinstance(n.metadata, Mapping) and n.metadata.get("memory_policy")
        ]
        if rows:
            consume_sources(rows)
    except Exception:
        _log.debug("consume_sources skipped for archive read", exc_info=True)


def search_archive(
    session_id: str,
    query: str,
    *,
    head_id: str | None = None,
    epoch_id: str | None = None,
    role: str | None = None,
    limit: int = DEFAULT_SEARCH_LIMIT,
    max_chars: int = DEFAULT_SEARCH_MAX_CHARS,
    max_tokens: int = DEFAULT_SEARCH_MAX_TOKENS,
    memory_readable: bool | None = None,
    db: Any = None,
) -> ArchiveSearchResult:
    """Losslessly search archived & active on-branch turns/tool outputs in ``record.sqlite``.

    Enforces read-boundary violations, branch ancestry, non-retracted/non-hidden/
    non-refused exclusion, ``memory_policy``, rollup resolution (depth 0/1/2),
    and bounded character/token output.
    """
    clean_query = str(query or "").strip()
    if not clean_query:
        return ArchiveSearchResult(
            session_id=session_id,
            head_id=head_id,
            query="",
            error="Search query must be non-empty.",
        )

    store = _resolve_db(session_id, db)
    violation = _check_archive_read_boundary(store, session_id)
    if violation:
        return ArchiveSearchResult(
            session_id=session_id,
            head_id=head_id,
            query=clean_query,
            error=violation,
        )

    sess = store.get_session(session_id) or {}
    resolved_head = head_id or sess.get("head_id") or None
    if not resolved_head:
        return ArchiveSearchResult(session_id=session_id, head_id=None, query=clean_query)

    graph = SessionNodeWriter(store, session_id).load()
    spine, turn_index, calls_by_caller, on_chain_summaries, node_owning_epoch = (
        _collect_branch_archive_context(graph, resolved_head)
    )
    if not spine:
        return ArchiveSearchResult(session_id=session_id, head_id=resolved_head, query=clean_query)

    mem_ok = _effective_archive_memory_readable(
        graph, resolved_head, list(on_chain_summaries.values()), memory_readable,
    )
    spine_pos = {nid: idx for idx, nid in enumerate(spine)}

    if epoch_id:
        leaf_ids, _kind = _resolve_epoch_to_leaf_ids(on_chain_summaries, epoch_id)
        if not leaf_ids:
            return ArchiveSearchResult(
                session_id=session_id,
                head_id=resolved_head,
                query=clean_query,
                error=f"Epoch {epoch_id!r} not found on active branch.",
            )
        scoped_spine = _epoch_delta_spine_ids(leaf_ids, on_chain_summaries, spine_pos)
    else:
        scoped_spine = spine

    role_filter = str(role or "").strip().lower()
    if role_filter == "code":
        role_filter = "tool"
    elif role_filter == "llm":
        role_filter = "assistant"

    sdir = _session_dir_path(store, session_id)
    hit_limit = max(1, min(int(limit or DEFAULT_SEARCH_LIMIT), MAX_SEARCH_LIMIT))
    char_budget = max(MIN_ARCHIVE_MAX_CHARS, min(int(max_chars or DEFAULT_SEARCH_MAX_CHARS), MAX_ARCHIVE_MAX_CHARS))
    tok_budget = max(64, int(max_tokens or DEFAULT_SEARCH_MAX_TOKENS))

    # Build candidate node sequence in chronological branch order (spine turn + its tool calls).
    candidates: list[tuple[Call, int, str]] = []
    for nid in scoped_spine:
        node = graph.nodes.get(nid)
        if node is not None:
            candidates.append((node, turn_index[nid], node_owning_epoch.get(nid, "")))
        for cid in calls_by_caller.get(nid, ()):
            cnode = graph.nodes.get(cid)
            if cnode is not None:
                candidates.append((cnode, turn_index[nid], node_owning_epoch.get(nid, "")))

    matched_hits: list[ArchiveSearchHit] = []
    matched_nodes: list[Call] = []
    for node, t_idx, owner_ep in candidates:
        md = node.metadata or {}
        if refused_text(md):
            continue
        if not mem_ok and _is_memory_tool_node(node):
            continue
        disp_role, tool_name, _sp, _tier = _role_and_provenance(node)
        if role_filter and disp_role != role_filter:
            continue
        full_text, from_spill = _node_full_text(node, session_dir=sdir, memory_readable=mem_ok)
        count, snippet = _match_text_and_snippet(full_text, clean_query)
        if count <= 0:
            continue
        matched_hits.append(
            ArchiveSearchHit(
                node_id=node.id,
                turn_index=t_idx,
                role=disp_role,
                tool_name=tool_name,
                epoch_id=owner_ep,
                snippet=snippet,
                match_count=count,
                spilled=from_spill,
            )
        )
        matched_nodes.append(node)

    total_hits = len(matched_hits)
    kept: list[ArchiveSearchHit] = []
    kept_nodes: list[Call] = []
    used_chars = 0
    used_tokens = 0
    truncated = False
    for hit, node in zip(matched_hits, matched_nodes):
        if len(kept) >= hit_limit:
            truncated = True
            break
        est_chars = len(hit.snippet) + len(hit.node_id) + 48
        est_tokens = _text_tokens(hit.snippet) + 16
        if kept and (used_chars + est_chars > char_budget or used_tokens + est_tokens > tok_budget):
            truncated = True
            break
        kept.append(hit)
        kept_nodes.append(node)
        used_chars += est_chars
        used_tokens += est_tokens

    _consume_archive_rows(kept_nodes)
    return ArchiveSearchResult(
        session_id=session_id,
        head_id=resolved_head,
        query=clean_query,
        hits=tuple(kept),
        total_hits=total_hits,
        truncated=truncated,
    )


def expand_archive(
    session_id: str,
    *,
    target: str = "",
    head_id: str | None = None,
    epoch_id: str | None = None,
    node_id: str | None = None,
    span_id: str | None = None,
    line_range: Sequence[int] | None = None,
    offset: int = 0,
    max_chars: int = DEFAULT_EXPAND_MAX_CHARS,
    max_tokens: int = DEFAULT_EXPAND_MAX_TOKENS,
    include_tool_calls: bool = True,
    memory_readable: bool | None = None,
    db: Any = None,
) -> ArchiveExpandResult:
    """Losslessly expand an archived epoch (depth 0/1/2 rollup), span, node, or turn range.

    Strictly enforces read boundaries, branch ancestry, non-retracted/non-hidden/
    non-refused guards, ``memory_policy``, and bounded character/token budgets.
    """
    store = _resolve_db(session_id, db)
    violation = _check_archive_read_boundary(store, session_id)
    if violation:
        return ArchiveExpandResult(
            session_id=session_id,
            head_id=head_id,
            target=str(target or epoch_id or node_id or span_id or ""),
            target_kind="error",
            error=violation,
        )

    parsed_range: tuple[int, int] | None = None
    if line_range is not None:
        try:
            parsed_range = _optional_line_range(line_range)
        except StageError as exc:
            return ArchiveExpandResult(
                session_id=session_id,
                head_id=head_id,
                target=str(target or node_id or ""),
                target_kind="error",
                error=str(exc),
            )

    sess = store.get_session(session_id) or {}
    resolved_head = head_id or sess.get("head_id") or None
    return _expand_archive_on_head(
        store,
        session_id,
        head_id=resolved_head,
        target=target,
        epoch_id=epoch_id,
        node_id=node_id,
        span_id=span_id,
        line_range=parsed_range,
        offset=offset,
        max_chars=max_chars,
        max_tokens=max_tokens,
        include_tool_calls=include_tool_calls,
        memory_readable=memory_readable,
    )


def _expand_archive_on_head(
    store: Any,
    session_id: str,
    *,
    head_id: str | None,
    target: str,
    epoch_id: str | None,
    node_id: str | None,
    span_id: str | None,
    line_range: tuple[int, int] | None,
    offset: int,
    max_chars: int,
    max_tokens: int,
    include_tool_calls: bool,
    memory_readable: bool | None,
) -> ArchiveExpandResult:
    raw_target = str(target or epoch_id or node_id or span_id or "").strip()
    if not raw_target:
        return ArchiveExpandResult(
            session_id=session_id,
            head_id=head_id,
            target="",
            target_kind="error",
            error="Specify target (epoch_id, rollup_id, span_id, node_id, or 'turns:start-end').",
        )
    if not head_id:
        return ArchiveExpandResult(
            session_id=session_id,
            head_id=None,
            target=raw_target,
            target_kind="error",
            error="Session has no active branch history.",
        )

    graph = SessionNodeWriter(store, session_id).load()
    spine, turn_index, calls_by_caller, on_chain_summaries, _owning = _collect_branch_archive_context(
        graph, head_id,
    )
    if not spine:
        return ArchiveExpandResult(
            session_id=session_id,
            head_id=head_id,
            target=raw_target,
            target_kind="error",
            error="Active branch has no visible turns.",
        )

    mem_ok = _effective_archive_memory_readable(
        graph, head_id, list(on_chain_summaries.values()), memory_readable,
    )
    spine_pos = {nid: idx for idx, nid in enumerate(spine)}
    allowed_path = _allowed_chain_node_ids(graph, head_id)
    sdir = _session_dir_path(store, session_id)

    target_kind = ""
    resolved_epoch_ids: tuple[str, ...] = ()
    selected_nodes: list[tuple[Call, int]] = []

    def _add_spine_with_calls(spine_ids: Sequence[str]) -> None:
        for sid_node in spine_ids:
            node = graph.nodes.get(sid_node)
            if node is not None:
                selected_nodes.append((node, turn_index[sid_node]))
            if include_tool_calls:
                for cid in calls_by_caller.get(sid_node, ()):
                    cnode = graph.nodes.get(cid)
                    if cnode is not None:
                        selected_nodes.append((cnode, turn_index[sid_node]))

    # 1. Explicit node_id
    if node_id:
        nid = str(node_id).strip()
        if nid not in allowed_path:
            return ArchiveExpandResult(
                session_id=session_id,
                head_id=head_id,
                target=nid,
                target_kind="node",
                error=f"Node {nid!r} is not accessible on the active branch.",
            )
        node = graph.nodes[nid]
        if not mem_ok and _is_memory_tool_node(node):
            return ArchiveExpandResult(
                session_id=session_id,
                head_id=head_id,
                target=nid,
                target_kind="node",
                error=f"Node {nid!r} is blocked while memory is off.",
            )
        target_kind = "node"
        t_idx = turn_index.get(nid) or turn_index.get(node.caller or "", 0)
        selected_nodes.append((node, t_idx))

    # 2. Explicit epoch_id
    elif epoch_id:
        leaf_ids, target_kind = _resolve_epoch_to_leaf_ids(on_chain_summaries, epoch_id)
        if not leaf_ids:
            return ArchiveExpandResult(
                session_id=session_id,
                head_id=head_id,
                target=str(epoch_id),
                target_kind="epoch",
                error=f"Epoch {epoch_id!r} not found on active branch.",
            )
        resolved_epoch_ids = tuple(leaf_ids)
        _add_spine_with_calls(_epoch_delta_spine_ids(leaf_ids, on_chain_summaries, spine_pos))

    # 3. Explicit span_id
    elif span_id:
        span_nodes, ep_ids = _resolve_span_node_ids(on_chain_summaries, spine, spine_pos, span_id)
        if not span_nodes:
            return ArchiveExpandResult(
                session_id=session_id,
                head_id=head_id,
                target=str(span_id),
                target_kind="span",
                error=f"Span {span_id!r} not found on active branch.",
            )
        target_kind = "span"
        resolved_epoch_ids = ep_ids
        _add_spine_with_calls(span_nodes)

    # 4. Auto-dispatch target string: turns:a-b | epoch/rollup | span | node
    else:
        turns_match = _TURNS_RANGE_RE.match(raw_target)
        if turns_match:
            total = len(spine)
            start = int(turns_match.group(1))
            end = int(turns_match.group(2)) if turns_match.group(2) is not None else start
            if start < 0:
                start = total + start + 1
            if end < 0:
                end = total + end + 1
            start = max(1, start)
            end = min(total, end)
            if start > end:
                return ArchiveExpandResult(
                    session_id=session_id,
                    head_id=head_id,
                    target=raw_target,
                    target_kind="turns",
                    error=f"Turn range {raw_target!r} selects no turns (branch has {total} turns).",
                )
            target_kind = "turns"
            _add_spine_with_calls(spine[start - 1 : end])
        else:
            leaf_ids, kind = _resolve_epoch_to_leaf_ids(on_chain_summaries, raw_target)
            if leaf_ids:
                target_kind = kind
                resolved_epoch_ids = tuple(leaf_ids)
                _add_spine_with_calls(_epoch_delta_spine_ids(leaf_ids, on_chain_summaries, spine_pos))
            else:
                span_nodes, ep_ids = _resolve_span_node_ids(on_chain_summaries, spine, spine_pos, raw_target)
                if span_nodes:
                    target_kind = "span"
                    resolved_epoch_ids = ep_ids
                    _add_spine_with_calls(span_nodes)
                elif raw_target in allowed_path:
                    node = graph.nodes[raw_target]
                    if not mem_ok and _is_memory_tool_node(node):
                        return ArchiveExpandResult(
                            session_id=session_id,
                            head_id=head_id,
                            target=raw_target,
                            target_kind="node",
                            error=f"Node {raw_target!r} is blocked while memory is off.",
                        )
                    target_kind = "node"
                    t_idx = turn_index.get(raw_target) or turn_index.get(node.caller or "", 0)
                    selected_nodes.append((node, t_idx))
                else:
                    return ArchiveExpandResult(
                        session_id=session_id,
                        head_id=head_id,
                        target=raw_target,
                        target_kind="error",
                        error=f"Target {raw_target!r} not found on active branch.",
                    )

    # Filter out refused and memory-disallowed nodes cleanly.
    filtered: list[tuple[Call, int]] = []
    for node, t_idx in selected_nodes:
        if refused_text(node.metadata or {}):
            continue
        if not mem_ok and _is_memory_tool_node(node):
            continue
        filtered.append((node, t_idx))

    total_items = len(filtered)
    start_offset = max(0, int(offset or 0))
    if start_offset >= total_items and total_items > 0:
        return ArchiveExpandResult(
            session_id=session_id,
            head_id=head_id,
            target=raw_target,
            target_kind=target_kind,
            resolved_epoch_ids=resolved_epoch_ids,
            items=(),
            total_items=total_items,
            offset=start_offset,
            truncated=False,
        )

    char_budget = max(MIN_ARCHIVE_MAX_CHARS, min(int(max_chars or DEFAULT_EXPAND_MAX_CHARS), MAX_ARCHIVE_MAX_CHARS))
    tok_budget = max(64, int(max_tokens or DEFAULT_EXPAND_MAX_TOKENS))

    expanded: list[ArchiveExpandedItem] = []
    consumed_nodes: list[Call] = []
    used_chars = 0
    used_tokens = 0
    truncated = False
    next_offset: int | None = None

    for idx in range(start_offset, total_items):
        node, t_idx = filtered[idx]
        disp_role, tool_name, speaker_kind, authority_tier = _role_and_provenance(node)
        text, from_spill = _node_full_text(node, session_dir=sdir, memory_readable=mem_ok)
        if line_range is not None and target_kind == "node":
            lines = text.splitlines()
            l_start, l_end = line_range
            if (lines and l_start > len(lines)) or (not lines and l_start > 1):
                return ArchiveExpandResult(
                    session_id=session_id,
                    head_id=head_id,
                    target=raw_target,
                    target_kind="node",
                    error=f"line_range [{l_start}, {l_end}] out of bounds ({len(lines)} lines).",
                )
            text = "\n".join(lines[l_start - 1 : min(l_end, len(lines))]) if lines else ""

        item_truncated = False
        rem_chars = char_budget - used_chars
        rem_tokens = tok_budget - used_tokens
        if expanded and (rem_chars < 160 or rem_tokens < 48):
            truncated = True
            next_offset = idx
            break

        if len(text) > rem_chars:
            keep = max(64, rem_chars - 48)
            text = text[:keep] + f"\n[... truncated ({len(text) - keep} chars omitted) ...]"
            item_truncated = True
            truncated = True

        item_tokens = _text_tokens(text)
        if item_tokens > rem_tokens:
            if expanded and rem_tokens < 48:
                truncated = True
                next_offset = idx
                break
            # Binary search clip to remaining token budget.
            lo, hi = 0, len(text)
            room = max(16, rem_tokens - 16)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if _text_tokens(text[:mid]) <= room:
                    lo = mid
                else:
                    hi = mid - 1
            text = text[:lo] + "\n[... truncated to token budget ...]"
            item_tokens = _text_tokens(text)
            item_truncated = True
            truncated = True

        expanded.append(
            ArchiveExpandedItem(
                node_id=node.id,
                turn_index=t_idx,
                role=disp_role,
                tool_name=tool_name,
                speaker_kind=speaker_kind,
                authority_tier=authority_tier,
                content=text,
                truncated=item_truncated,
                spilled=from_spill,
            )
        )
        consumed_nodes.append(node)
        used_chars += len(text) + 64
        used_tokens += item_tokens + 16
        if item_truncated and idx + 1 < total_items:
            next_offset = idx + 1
            break

    _consume_archive_rows(consumed_nodes)
    return ArchiveExpandResult(
        session_id=session_id,
        head_id=head_id,
        target=raw_target,
        target_kind=target_kind,
        resolved_epoch_ids=resolved_epoch_ids,
        items=tuple(expanded),
        total_items=total_items,
        offset=start_offset,
        truncated=truncated,
        next_offset=next_offset,
    )


__all__ = [
    "CLM_STAGE_SPACE",
    "CLM_STAGE_SCHEMA_VERSION",
    "DEFAULT_BRANCH_ID",
    "ROOT_EPOCH_ANCHOR",
    "MAX_STAGED_PINS",
    "MAX_STAGED_NOTES",
    "MAX_NOTE_CHARS",
    "MAX_STAGED_PRUNES",
    "MAX_PRUNE_REASON_CHARS",
    "MAX_STAGE_BYTES",
    "NOTE_SECTIONS",
    "StageError",
    "ArchiveAccessError",
    "StagedPin",
    "StagedNote",
    "StagedPrune",
    "StageManifest",
    "PendingEpochCommit",
    "ArchiveSearchHit",
    "ArchiveSearchResult",
    "ArchiveExpandedItem",
    "ArchiveExpandResult",
    "stage_key",
    "resolve_branch_and_anchor",
    "stage_pin",
    "unstage_pin",
    "stage_note",
    "stage_prune",
    "get_stage",
    "clear_stage",
    "record_pending_epoch_commit",
    "peek_pending_epoch_commit",
    "consume_pending_epoch_commit",
    "clear_pending_epoch_commit",
    "search_archive",
    "expand_archive",
]
