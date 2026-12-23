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
- the background jobs still running, one line each (Claude Code);
- the paths of files read and changed, never their contents, added to the
  previous summary's lists (Pi's cumulative file tracking).

Skill bodies and file contents are not restored: they are long and the
model can read them again.
"""
from __future__ import annotations

import json
import logging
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


def _owner_quotes(graph: Any, head_id: Optional[str], covers: list[str]) -> str:
    """Quote visible original messages only, never the augmented model input."""
    from openprogram.state.authority import normalize_authority
    from openprogram.state.memory.chat_references import is_runtime_turn
    from openprogram.state.store.session.reading.visibility import render_spine

    if not head_id or not covers:
        return ""
    eligible = set(covers).difference(graph.retracted)
    recent = []
    for nid in reversed(render_spine(graph, head_id)):
        node = graph.nodes[nid]
        if nid not in eligible or not node.is_user() or not isinstance(node.output, str):
            continue
        meta = node.metadata or {}
        if (nid == "ROOT" or not node.output.strip() or meta.get("expose") == "hidden"
                or meta.get("source") == "import" or is_runtime_turn(meta)):
            continue
        authority = normalize_authority(meta)
        if (authority.get("authority_tier") != "owner" or authority.get("speaker_kind") != "owner"
                or authority.get("interaction") != "interactive"):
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
    for node in graph.nodes.values():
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


def _job_lines(session_id: str) -> list[str]:
    from openprogram.state.facts import execution as execution_facts
    return [f"- {job_id} {name}: {status}".replace("  ", " ")
            for job_id, name, status in execution_facts.unfinished_jobs(session_id)]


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


__all__ = ["restored", "restored_state", "approved_plan", "file_lists",
           "RESTORED_TOKENS", "PLAN_TOKENS", "MAX_PATHS", "RESTORED_FILES"]
