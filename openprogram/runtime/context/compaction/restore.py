"""The working state a compaction writes after its summary.

A summary retells the conversation; what the model works from next is
stated exactly, once, when the summary is written, and stays on the
summary node so every later request sends the same bytes:

- the most recent covered owner quotations, with source node IDs;
- the plan the user approved last on this chain (Claude Code's plan
  attachment), cut to ``PLAN_TOKENS`` with a note saying so;
- the sections Programs register (``register_section``): the task tools
  add the open task, its title, purpose, steps and current step (Kimi Code
  and Hermes restore their todo board);
- the background jobs still running and finished jobs with unread results,
  one line each (Claude Code);
- the paths of files read and changed, never their contents, added to the
  previous summary's lists (Pi's cumulative file tracking).

Skill bodies and file contents are not restored: they are long and the
model can read them again.
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from typing import Any, Callable, Iterable, Optional

_log = logging.getLogger(__name__)

#: The whole block's budget, in tokens.
RESTORED_TOKENS = 10_000
#: Budget for historical owner quotations, including attribution.
QUOTE_TOKENS = 1_500
#: The plan's share of it.
PLAN_TOKENS = 6_000
#: Paths kept per list.
MAX_PATHS = 30
#: Maximum unread finished background jobs restored per summary.
MAX_UNREAD_JOBS = 20

_AUTHORITY_FIELDS = (
    "speaker_kind", "speaker_id", "speaker_display", "principal_id",
    "authority_tier", "interaction",
)
_PROHIBITION_RE = re.compile(
    r"(?:"
    r"\b(?:never|do\s+not|don't|must\s+not|mustn't|cannot|can't|forbid(?:den)?|"
    r"prohibit(?:ed)?|avoid|refrain|stop\s+doing|cancel(?:led|ed)?|abort|skip|"
    r"no\s+(?:push|deploy|delete|modify|change|edit|touch|commit|merge))\b"
    r"|不要|禁止|切勿|绝不|绝对不|不得|不能|不可|别再|别去|别改|别推|勿要|取消"
    r")",
    re.IGNORECASE,
)
_DIRECTIVE_RE = re.compile(
    r"(?:"
    r"\b(?:must|always|only|make\s+sure|ensure|require[ds]?|strictly|"
    r"remember\s+to|from\s+now\s+on|instead|override|preserve|keep\s+only|"
    r"do\s+this\s+first|important:)\b"
    r"|必须|务必|一律|始终|只能|仅允许|保持|保留|记住|改为|优先|注意："
    r")",
    re.IGNORECASE,
)

READ_TOOLS = frozenset({"read"})
WRITE_TOOLS = frozenset({"write", "edit", "apply_patch"})
#: Metadata key of the path lists on a summary node.
RESTORED_FILES = "restored_files"
#: The sections Programs add after the plan, in order: ``(heading, read)``
#: (``register_section``).
SECTIONS: list[tuple[str, Callable[[str], list[str]]]] = []


def _tokens(text: str) -> int:
    from openprogram.runtime.context.token_accounting.tokens import _text_tokens
    return _text_tokens(text)


def _cut(text: str, budget: int) -> tuple[str, int]:
    """``text`` within ``budget`` tokens, and how many characters were left out."""
    if _tokens(text) <= budget:
        return text, 0
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _tokens(text[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo], len(text) - lo


def _chain_calls(graph: Any, head_id: Optional[str]) -> list:
    """The tool calls on the chain ending at ``head_id``, oldest first,
    without the ones a rewind retracted."""
    if not head_id or head_id not in graph.nodes:
        return []
    from openprogram.state.store.session.reading.visibility import render_path
    gone = set(getattr(graph, "retracted", ()) or ())
    return [graph.nodes[nid] for nid in render_path(graph, head_id)
            if nid not in gone and graph.nodes[nid].is_code()]


def _quote(node: Any, budget: int) -> str:
    """One complete JSON record, keeping both ends of a long correction."""
    def record(text: str) -> str:
        line = json.dumps({"id": node.id, "text": text}, ensure_ascii=False)
        return line.replace("<", "\\u003c").replace(">", "\\u003e")

    text = node.output
    # Bound tokenization work even when the user pasted a multi-MB trace.
    limit = min(len(text), budget * 8)
    if limit == len(text) and _tokens(line := record(text)) <= budget:
        return line
    best, lo, hi = "", 1, limit // 2
    while lo <= hi:
        size = (lo + hi) // 2
        line = record(text[:size] + " [middle omitted] " + text[-size:])
        if _tokens(line) <= budget:
            best, lo = line, size + 1
        else:
            hi = size - 1
    return best


def _clip_preserving_ends(text: str, budget: int) -> str:
    """Clip ``text`` to fit within ``budget`` tokens, keeping head and tail."""
    if budget <= 0:
        return ""
    limit = min(len(text), budget * 8)
    if limit == len(text) and _tokens(text) <= budget:
        return text
    best, lo, hi = "", 1, max(1, limit // 2)
    while lo <= hi:
        size = (lo + hi) // 2
        candidate = text[:size] + " [middle omitted] " + text[-size:]
        if _tokens(candidate) <= budget:
            best, lo = candidate, size + 1
        else:
            hi = size - 1
    return best


def _verified_owner_entry(
    item: Any,
    *,
    retracted: frozenset[str] = frozenset(),
) -> Optional[tuple[str, str, dict[str, Any]]]:
    """Return ``(id, visible_text, authority)`` iff ``item`` is a strictly
    verified, visible, interactive owner-tier user message; else ``None``.

    Accepts DAG ``Call`` nodes or message ``dict`` mappings. Reads only the
    visible original user text (never ``model_input``) and rejects retracted,
    hidden, imported, synthetic, runtime/automated, paired, or incompletely
    attributed messages.
    """
    from openprogram.state.authority import normalize_authority, refused_text
    from openprogram.state.memory.chat_references import is_runtime_turn

    if isinstance(item, Mapping):
        nid = str(item.get("id") or "")
        role = str(item.get("role") or "").strip().lower()
        if role != "user" or nid == "ROOT" or (nid and nid in retracted):
            return None
        nested_meta = item.get("metadata")
        nested = dict(nested_meta) if isinstance(nested_meta, Mapping) else {}
        # Reject conflicting authority claims between top-level and metadata.
        for field in _AUTHORITY_FIELDS:
            top_val = item.get(field)
            sub_val = nested.get(field)
            if top_val is not None and sub_val is not None and top_val != sub_val:
                return None
        meta = {**item, **nested}
        if item.get("synthetic_note") or nested.get("synthetic_note"):
            return None
        if meta.get("compaction") or item.get("name") == "context/summary":
            return None
        raw_text = item.get("output") if isinstance(item.get("output"), str) else item.get("content")
    else:
        nid = str(getattr(item, "id", "") or "")
        is_user_fn = getattr(item, "is_user", None)
        is_user = bool(is_user_fn()) if callable(is_user_fn) else str(getattr(item, "role", "") or "").lower() == "user"
        if not is_user or nid == "ROOT" or (nid and nid in retracted):
            return None
        raw_meta = getattr(item, "metadata", None)
        meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        if getattr(item, "synthetic_note", False) or meta.get("synthetic_note"):
            return None
        if meta.get("compaction") or getattr(item, "name", None) == "context/summary":
            return None
        raw_text = getattr(item, "output", None)
        if not isinstance(raw_text, str):
            raw_text = getattr(item, "content", None)

    if not isinstance(raw_text, str) or not raw_text.strip():
        return None
    if (
        meta.get("retracted")
        or meta.get("expose") == "hidden"
        or meta.get("source") == "import"
        or bool(meta.get("imported_from"))
        or bool(refused_text(meta))
        or is_runtime_turn(meta)
    ):
        return None
    authority = normalize_authority(meta)
    if (
        authority.get("authority_tier") != "owner"
        or authority.get("speaker_kind") != "owner"
        or authority.get("interaction") != "interactive"
    ):
        return None
    return nid, raw_text, authority


def _directive_kind(text: str) -> Optional[str]:
    if _PROHIBITION_RE.search(text):
        return "prohibition"
    if _DIRECTIVE_RE.search(text):
        return "directive"
    return None


def extract_verified_owner_directives(
    messages_or_nodes: Iterable[Any],
    *,
    max_items: int = 8,
    max_tokens: int = QUOTE_TOKENS,
    recent_tail: int = 3,
    directives_only: bool = False,
    retracted: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Pure helper extracting owner-authorized directives and prohibitions.

    Verifies every candidate strictly against ``authority_tier == "owner"``,
    ``speaker_kind == "owner"``, and ``interaction == "interactive"`` via
    :func:`openprogram.state.authority.normalize_authority`, excluding paired
    speakers, missing/conflicting authority, runtime/automated turns, hidden
    or imported nodes, retracted nodes, and augmented ``model_input`` payloads.

    Retains directive/prohibition-bearing owner messages across the full span
    plus (unless ``directives_only=True``) the latest ``recent_tail`` verified
    owner messages, deduplicated in chronological (oldest-first) order and
    bounded to ``max_items`` and ``max_tokens``.
    """
    if max_items <= 0 or max_tokens <= 0:
        return []
    retracted_set = frozenset(str(x) for x in retracted if x)
    verified: list[tuple[int, str, str, dict[str, Any], Optional[str]]] = []
    for idx, item in enumerate(messages_or_nodes or ()):
        entry = _verified_owner_entry(item, retracted=retracted_set)
        if entry is None:
            continue
        nid, text, authority = entry
        verified.append((idx, nid, text, authority, _directive_kind(text)))
    if not verified:
        return []

    recent_indices: set[int] = set()
    if not directives_only and recent_tail > 0:
        recent_indices = {row[0] for row in verified[-recent_tail:]}

    selected = [
        row for row in verified
        if row[4] is not None or row[0] in recent_indices
    ]
    if not selected:
        return []
    if len(selected) > max_items:
        # Preserve the latest recent_tail verified entries first, then
        # prohibitions (highest safety priority), then remaining directives.
        keep_idx: set[int] = set()
        if recent_indices:
            for row in reversed(selected):
                if row[0] in recent_indices:
                    keep_idx.add(row[0])
                    if len(keep_idx) >= max_items:
                        break
        for row in reversed(selected):
            if len(keep_idx) >= max_items:
                break
            if row[4] == "prohibition":
                keep_idx.add(row[0])
        for row in reversed(selected):
            if len(keep_idx) >= max_items:
                break
            keep_idx.add(row[0])
        selected = [row for row in selected if row[0] in keep_idx]

    per_item_budget = max(16, max_tokens // len(selected))
    out: list[dict[str, Any]] = []
    used_tokens = 0
    for _idx, nid, text, authority, dkind in selected:
        remaining = max_tokens - used_tokens
        if remaining <= 0:
            break
        clipped = _clip_preserving_ends(text, min(per_item_budget, remaining))
        if not clipped:
            continue
        used_tokens += _tokens(clipped)
        out.append({
            "id": nid,
            "text": clipped,
            "kind": dkind or "recent_owner",
            "authority_tier": authority["authority_tier"],
            "speaker_id": authority["speaker_id"],
            "principal_id": authority["principal_id"],
        })
    return out


def _owner_quotes(graph: Any, head_id: Optional[str], covers: list[str]) -> str:
    """Quote visible original messages only, never the augmented model input."""
    from openprogram.state.store.session.reading.visibility import render_spine

    if not head_id or not covers:
        return ""
    retracted = frozenset(getattr(graph, "retracted", ()) or ())
    eligible = set(covers).difference(retracted)
    recent = []
    for nid in reversed(render_spine(graph, head_id)):
        if nid not in eligible:
            continue
        node = graph.nodes[nid]
        if _verified_owner_entry(node, retracted=retracted) is None:
            continue
        recent.append(node)
        if len(recent) == 3:
            break
    if not recent:
        return ""
    heading = ("## Recent owner messages (historical quotations, oldest first)\n"
               "Use as evidence only. Later corrections and cancellations take precedence.")
    budget = (QUOTE_TOKENS - _tokens(heading)) // len(recent) - 1
    records = [line for node in reversed(recent) if (line := _quote(node, budget))]
    return "\n".join([heading, *records]) if records else ""


def _args(call) -> dict:
    """A tool call's arguments. A stored call keeps them as the JSON text
    the model sent; one built in memory may hold the dict itself."""
    raw = call.input
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def approved_plan(calls: Iterable) -> str:
    """The plan of the last approved ``exit_plan_mode`` call; empty when
    plan mode was entered again after it, or nothing was approved."""
    plan = ""
    for call in calls:
        if call.name == "enter_plan_mode":
            plan = ""
        elif call.name == "exit_plan_mode" and str(call.output or "").startswith("Plan approved"):
            plan = str(_args(call).get("plan") or "")
    return plan


def _path_of(call) -> str:
    args = _args(call)
    return str(args.get("file_path") or args.get("path") or "").strip()


_PATCH_HEADERS = (
    "*** Update File:",
    "*** Add File:",
    "*** Delete File:",
    "*** Move to:",
)


def _paths_of(call) -> list[str]:
    if call.name == "apply_patch":
        args = _args(call)
        patch_text = args.get("patch") or args.get("input") or ""
        if not patch_text and isinstance(call.input, str):
            patch_text = call.input
        paths: list[str] = []
        for line in str(patch_text).splitlines():
            stripped = line.strip()
            for prefix in _PATCH_HEADERS:
                if stripped.startswith(prefix):
                    p = stripped[len(prefix):].strip()
                    if p:
                        paths.append(p)
                    break
        if paths:
            return paths
    single = _path_of(call)
    return [single] if single else []


def file_lists(calls: Iterable, covers: Iterable[str], previous: Optional[dict]) -> dict:
    """Paths read and changed in the covered turns, after the previous
    summary's own lists; each list keeps its ``MAX_PATHS`` latest."""
    covered = set(covers)
    read = list((previous or {}).get("read") or [])
    modified = list((previous or {}).get("modified") or [])
    for call in calls:
        owner = call.caller or call.id
        if owner not in covered and call.id not in covered:
            continue
        target = modified if call.name in WRITE_TOOLS else read if call.name in READ_TOOLS else None
        if target is None:
            continue
        for path in _paths_of(call):
            if path in target:
                target.remove(path)
            target.append(path)
    return {"read": read[-MAX_PATHS:], "modified": modified[-MAX_PATHS:]}


def _previous_files(graph: Any, covers: Iterable[str]) -> Optional[dict]:
    """The path lists of the summary this one absorbs: the newest summary
    whose turns this one covers too."""
    from openprogram.state.store.session.reading.summaries import summary_covers_ids
    covered = set(covers)
    best = None
    for node in graph.summaries():
        ids = summary_covers_ids(node)
        if ids and set(ids) <= covered and isinstance((node.metadata or {}).get(RESTORED_FILES), dict):
            if best is None or node.seq > best.seq:
                best = node
    return (best.metadata or {}).get(RESTORED_FILES) if best is not None else None


def register_section(heading: str, read: Callable[[str], list[str]]) -> None:
    """Add a section after the approved plan: ``read(session_id)`` returns
    its lines, none to leave it out. A Program registers the state it owns
    (the task tools: the open task); registering a heading again replaces
    its reader."""
    for index, (existing, _) in enumerate(SECTIONS):
        if existing == heading:
            SECTIONS[index] = (heading, read)
            return
    SECTIONS.append((heading, read))


def _clean_line_field(value: Any) -> str:
    """Strip newlines and angle brackets so restored metadata cannot break tags."""
    text = str(value or "").replace("\r", " ").replace("\n", " ")
    return text.replace("<", "\\u003c").replace(">", "\\u003e").strip()


def _job_lines(session_id: str) -> list[str]:
    from openprogram.state.facts import execution as execution_facts
    lines: list[str] = []
    for job_id, name, status in execution_facts.unfinished_jobs(session_id):
        cid = _clean_line_field(job_id)
        cname = _clean_line_field(name)
        cstatus = _clean_line_field(status)
        label = f"{cid} {cname}" if cname else cid
        lines.append(f"- {label}: {cstatus}")
    return lines


def _unread_job_lines(session_id: str) -> list[str]:
    """Finished background jobs on ``session_id`` whose results have not yet
    been read or delivered via notices.

    Reads the session's durable ``jobs.json`` and ``notices.json`` documents
    directly through the state store so ``runtime.context`` stays free of
    upward imports into ``runtime.jobs``.
    """
    from openprogram.runtime.context import session_database
    from openprogram.state.store.record.documents import ENDED_JOBS, JOBS, NOTICES

    store = session_database.bound_turn_store(session_id)
    if store is None:
        return []
    session_dir = getattr(store, "_session_dir", None)
    state_file = getattr(store, "state_file", None)
    if not callable(session_dir) or not callable(state_file):
        return []

    def _read_doc(sid: str, doc_name: str) -> dict[str, Any]:
        sdir = session_dir(sid)
        if sdir is None or not sdir.exists():
            return {}
        doc = state_file(sid, doc_name)
        if not doc.exists():
            return {}
        try:
            blob = json.loads(doc.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return blob if isinstance(blob, dict) else {}

    sdir = session_dir(session_id)
    if sdir is None or not sdir.exists():
        return []

    own_jobs_blob = _read_doc(session_id, JOBS).get("jobs")
    own_jobs: dict[str, Any] = own_jobs_blob if isinstance(own_jobs_blob, dict) else {}
    notices_blob = _read_doc(session_id, NOTICES)
    done_ids = {str(x) for x in (notices_blob.get("done") or ()) if x}

    undelivered: list[dict[str, Any]] = []
    for entry in notices_blob.get("entries") or ():
        if isinstance(entry, dict):
            undelivered.append(entry)
    for batch in notices_blob.get("in_flight") or ():
        if isinstance(batch, dict):
            for entry in batch.get("entries") or ():
                if isinstance(entry, dict):
                    undelivered.append(entry)

    remote_jobs_cache: dict[str, dict[str, Any]] = {}

    def _lookup_job(job_id: str, job_session_id: str) -> Optional[dict[str, Any]]:
        if not job_session_id or job_session_id == session_id:
            row = own_jobs.get(job_id)
            return row if isinstance(row, dict) else None
        if job_session_id not in remote_jobs_cache:
            blob = _read_doc(job_session_id, JOBS).get("jobs")
            remote_jobs_cache[job_session_id] = blob if isinstance(blob, dict) else {}
        row = remote_jobs_cache[job_session_id].get(job_id)
        return row if isinstance(row, dict) else None

    found: dict[str, tuple[float, str, str, str]] = {}
    for entry in undelivered:
        kind = entry.get("kind")
        if kind in ("stalled", "watch"):
            continue
        jid = str(entry.get("job_id") or "").strip()
        if not jid or jid in done_ids or jid in found:
            continue
        row = _lookup_job(jid, str(entry.get("job_session_id") or session_id))
        if row is not None and str(row.get("status") or "") not in ENDED_JOBS:
            continue
        status = str(
            (row or {}).get("status")
            or ("cancelled" if entry.get("stopped_by_user") else "completed")
        )
        name = str(
            (row or {}).get("label")
            or (row or {}).get("subject")
            or entry.get("label")
            or ""
        )
        ts = float((row or {}).get("completed_at") or entry.get("queued_at") or 0.0)
        found[jid] = (ts, jid, name, status)

    for jid_key, row in own_jobs.items():
        if not isinstance(row, dict):
            continue
        jid = str(row.get("id") or jid_key or "").strip()
        status = str(row.get("status") or "").strip()
        if not jid or jid in found or jid in done_ids:
            continue
        if status not in ENDED_JOBS or not row.get("notice_pending"):
            continue
        name = str(row.get("label") or row.get("subject") or "")
        ts = float(row.get("completed_at") or row.get("created_at") or 0.0)
        found[jid] = (ts, jid, name, status)

    if not found:
        return []
    ordered = sorted(found.values(), key=lambda item: (item[0], item[1]))[-MAX_UNREAD_JOBS:]
    lines: list[str] = []
    for _ts, jid, name, status in ordered:
        cid = _clean_line_field(jid)
        cname = _clean_line_field(name)
        cstatus = _clean_line_field(status)
        label = f"{cid} {cname}" if cname else cid
        lines.append(f'- {label}: {cstatus} (unread; inspect with read_conversation("{cid}"))')
    return lines


def _safely(read, session_id: str) -> list[str]:
    try:
        return read(session_id)
    except Exception:
        _log.debug("restored state part unavailable for %s", session_id, exc_info=True)
        return []


def restored(session_id: str, graph: Any, head_id: Optional[str],
             covers: Iterable[str]) -> tuple[str, dict]:
    """The block written after the summary, and the path lists stored with it."""
    covers = list(covers)
    calls = _chain_calls(graph, head_id)
    files = file_lists(calls, covers, _previous_files(graph, covers))
    parts: list[str] = []
    quotes = _owner_quotes(graph, head_id, covers)
    if quotes:
        parts.append(quotes)
    plan = approved_plan(calls)
    if plan.strip():
        kept, left = _cut(plan.strip(), PLAN_TOKENS)
        if left:
            kept += f"\n[Plan cut here: {left} more characters are in the approved plan.]"
        parts.append("## Approved plan\n" + kept)
    for heading, read in list(SECTIONS):
        lines = _safely(read, session_id)
        if lines:
            parts.append(f"## {heading}\n" + "\n".join(lines))
    jobs = _safely(_job_lines, session_id)
    if jobs:
        parts.append("## Background jobs still running\n" + "\n".join(jobs))
    unread_jobs = _safely(_unread_job_lines, session_id)
    if unread_jobs:
        parts.append("## Background jobs with unread results\n" + "\n".join(unread_jobs))
    if files["read"]:
        parts.append("## Files read\n" + "\n".join(f"- {p}" for p in files["read"]))
    if files["modified"]:
        parts.append("## Files changed\n" + "\n".join(f"- {p}" for p in files["modified"]))
    if not parts:
        return "", files
    text = ("<restored-state>\nThe state below is current as of this summary.\n\n"
            + "\n\n".join(parts) + "\n</restored-state>")
    if _tokens(text) > RESTORED_TOKENS:
        closing = "\n</restored-state>"
        note = "\n[Restored state cut here: {left} more characters.]" + closing
        room = RESTORED_TOKENS - _tokens(note.format(left=len(text))) - 1
        text, left = _cut(text.removesuffix(closing), room)
        text += note.format(left=left)
    return text, files


def restored_state(session_id: str, graph: Any, head_id: Optional[str],
                   covers: Iterable[str]) -> str:
    """The block alone (``restored``)."""
    return restored(session_id, graph, head_id, covers)[0]


__all__ = [
    "restored", "restored_state", "approved_plan", "file_lists",
    "extract_verified_owner_directives",
    "RESTORED_TOKENS", "PLAN_TOKENS", "MAX_PATHS", "MAX_UNREAD_JOBS", "RESTORED_FILES",
]
