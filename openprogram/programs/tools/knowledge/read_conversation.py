"""The ``read_conversation`` tool implementation."""
from __future__ import annotations

from openprogram.programs._host.runtime import function
from openprogram.programs._authoring.helpers import current_session_id

_DESC = (
    "Read a branch transcript or agent `execution_id` result (defaults to current session; "
    "find IDs via `search_sessions`, `list_sessions`, or `list_agents`). "
    "Pass `around_message_id` or `find` to jump to a match with surrounding turns."
)

_JUMP_LEAD_TURNS = 3
_JUMP_TRAIL_TURNS = 4
_FOLDED_RESULT_CHARS = 220


@function(
    name="read_conversation",
    description=_DESC,
    toolset=["core"],
)
def read_conversation(
    session_id: str = "",
    head_id: str = "",
    start_turn: int = 0,
    end_turn: int = 0,
    include_function_calls: bool = True,
    max_chars: int = 60000,
    find: str = "",
    around_message_id: str = "",
) -> str:
    """Render a session branch as readable text.

    Args:
        session_id: Session/branch/agent or `execution_id` (empty = current).
        head_id: Branch tip `HEAD` (empty = active branch).
        start_turn: 1-based start (0 = first; negative = from end).
        end_turn: 1-based end (0 = last; -1 = last).
        include_function_calls: Include tool calls (default true).
        max_chars: Max output chars.
        find: Jump to the first turn containing this phrase (±3–4 turns).
        around_message_id: Jump to this message ID with ±3–4 surrounding turns.
    """
    return _read_conversation_impl(
        session_id=session_id,
        head_id=head_id,
        start_turn=start_turn,
        end_turn=end_turn,
        include_function_calls=include_function_calls,
        max_chars=max_chars,
        find=find,
        around_message_id=around_message_id,
    )


def _msg_text(msg: dict) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(b.get("text") or "") for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _fold_tool_output(rendered: str) -> str:
    """Fold long multi-line tool result blocks when jumping via ``find`` / ``around_message_id``."""
    out: list[str] = []
    lines = rendered.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line == "    result:":
            j = i + 1
            body: list[str] = []
            while j < len(lines) and lines[j].startswith("      "):
                body.append(lines[j][6:])
                j += 1
            joined = " ".join(" ".join(body).split())
            if len(joined) > _FOLDED_RESULT_CHARS or len(body) > 3:
                clipped = joined[:_FOLDED_RESULT_CHARS].rstrip() + "…" if len(joined) > _FOLDED_RESULT_CHARS else joined
                out.append(f"    result: {clipped} (folded; re-read with start_turn/end_turn for full tool output)")
            else:
                out.append(line)
                out.extend(lines[i + 1:j])
            i = j
            continue
        out.append(line)
        i += 1
    return "\n".join(out) + ("\n" if rendered.endswith("\n") else "")


def _locate_jump_turn(
    store,
    sid: str,
    head: str,
    *,
    around_message_id: str,
    find: str,
    include_function_calls: bool,
) -> tuple[int | None, int, str | None]:
    """Return ``(1-based match_idx, total_turns, error_message)``."""
    branch = store.get_branch(sid, head or None) or []
    total = len(branch)
    if not total:
        return None, 0, f"[transcript] session {sid} has no messages on this branch."

    if around_message_id:
        wanted = around_message_id.strip()
        for idx, msg in enumerate(branch, 1):
            if str(msg.get("id") or "") == wanted:
                return idx, total, None
        # Tool calls hang off their caller turn; resolve caller onto the branch.
        for msg in store.get_messages(sid) or []:
            if str(msg.get("id") or "") == wanted and msg.get("caller"):
                caller = str(msg["caller"])
                for idx, turn in enumerate(branch, 1):
                    if str(turn.get("id") or "") == caller:
                        return idx, total, None
        return None, total, (
            f"[read_conversation] message {wanted!r} was not found on the active branch "
            f"of session {sid} ({total} turns)."
        )

    needle = " ".join(find.split()).casefold()
    for idx, msg in enumerate(branch, 1):
        if needle in " ".join(_msg_text(msg).split()).casefold():
            return idx, total, None

    if include_function_calls:
        from openprogram.state.store.session.reading import parts as reply_parts

        calls_by_caller: dict[str, list[dict]] = {}
        for msg in store.get_messages(sid) or []:
            if msg.get("role") == "tool" and msg.get("caller"):
                calls_by_caller.setdefault(str(msg["caller"]), []).append(msg)
        for idx, msg in enumerate(branch, 1):
            for cv in reply_parts.calls_of(msg):
                blob = " ".join((
                    str(cv.name or ""),
                    reply_parts.input_text(cv.seen_input),
                    str(cv.seen_output or ""),
                )).casefold()
                if needle in blob:
                    return idx, total, None
            for call in calls_by_caller.get(str(msg.get("id") or ""), []):
                cv = reply_parts.call_of(call)
                blob = " ".join((
                    str(cv.name or call.get("function") or ""),
                    reply_parts.input_text(cv.seen_input),
                    str(cv.seen_output or ""),
                    _msg_text(call),
                )).casefold()
                if needle in blob:
                    return idx, total, None

    return None, total, (
        f"[read_conversation] no turn in session {sid} matched {find!r} ({total} turns)."
    )


def _read_conversation_impl(
    session_id: str = "",
    head_id: str = "",
    start_turn: int = 0,
    end_turn: int = 0,
    include_function_calls: bool = True,
    max_chars: int = 60000,
    find: str = "",
    around_message_id: str = "",
) -> str:
    raw_sid = (session_id or "").strip()
    explicit_head = (head_id or "").strip()
    cur = current_session_id() or ""

    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.peer_agents.addressing import (
        _normalize_existing_target,
        _session_meta,
        agents_named,
        resolve_existing_target,
    )
    store = default_db()

    sid = raw_sid
    head = explicit_head
    if not sid:
        sid = cur
        if not sid:
            return (
                "[read_conversation error] no session_id given and no current "
                "session — pass a session_id (see list_agents)."
            )
    elif explicit_head:
        # Exact historical head requested via ``head_id`` parameter: resolve
        # ``session_id`` if given as a session title, and do NOT snap ``head``.
        if _session_meta(store, sid) is None:
            matched_sid, title_err = _resolve_session_by_title_or_agent(store, sid, cur)
            if title_err:
                return title_err
            if matched_sid:
                sid = matched_sid
    else:
        # 1) Exact session_id -> read its active branch.
        if _session_meta(store, sid) is not None:
            head = ""
        else:
            # 2) SID:OLD_HEAD where prefix is an existing session -> snap stale
            #    branch heads onto the branch's current live tip.
            cand_sid, colon, cand_head = sid.partition(":")
            if colon and cand_sid.strip() and cand_head.strip() and _session_meta(store, cand_sid.strip()) is not None:
                sid = cand_sid.strip()
                raw_head = cand_head.strip()
                st, snapped = _normalize_existing_target(sid, raw_head)
                head = str(snapped) if (st == "ok" and isinstance(snapped, str)) else raw_head
            else:
                # 3) Execution ID (replaces job_output).
                result = _execution_result(sid)
                if result is not None:
                    return result
                # 4) Named branch or spawned agent label (normalized to live/archived tip).
                b_status, b_payload = resolve_existing_target(sid, cur, allow_archived=True)
                if b_status == "ok":
                    sid, head = b_payload  # type: ignore[misc]
                    sid = str(sid)
                    head = str(head or "")
                elif b_status == "ambiguous":
                    return f"[read_conversation error] {b_payload}"
                else:
                    # 5) Exact session title (including titles containing `:`) or saved Agent name.
                    matched_sid, title_err = _resolve_session_by_title_or_agent(store, sid, cur)
                    if title_err:
                        return title_err
                    if matched_sid:
                        sid = matched_sid
                        head = ""
                        sess_head = (_session_meta(store, sid) or {}).get("head_id")
                        if sess_head:
                            st, snapped = _normalize_existing_target(sid, str(sess_head))
                            if st == "ok" and isinstance(snapped, str):
                                head = snapped

    from openprogram.state.store.session.reading.transcript import render_session_transcript, session_read_violation
    from openprogram.state.memory.policy import consume_sources
    try:
        violation = session_read_violation(store, sid)
        if violation:
            return "[read_conversation error] " + violation
        jump_prefix = ""
        resolved_start = int(start_turn)
        resolved_end = int(end_turn)
        want_around = (around_message_id or "").strip()
        want_find = (find or "").strip()
        jumped = False
        if (want_around or want_find) and resolved_start == 0 and resolved_end == 0:
            match_idx, total, notice = _locate_jump_turn(
                store,
                sid,
                head,
                around_message_id=want_around,
                find=want_find,
                include_function_calls=bool(include_function_calls),
            )
            if notice is not None or match_idx is None:
                return notice or f"[read_conversation] no match in session {sid}."
            resolved_start = max(1, match_idx - _JUMP_LEAD_TURNS)
            resolved_end = min(total, match_idx + _JUMP_TRAIL_TURNS)
            jumped = True
            label = f"message {want_around}" if want_around else f"phrase {want_find!r}"
            jump_prefix = (
                f"[matched {label} at turn {match_idx} of {total}; "
                f"showing turns {resolved_start}-{resolved_end}]\n"
            )
        rendered = render_session_transcript(
            sid,
            head_id=head or None,
            start_turn=resolved_start,
            end_turn=resolved_end,
            include_function_calls=bool(include_function_calls),
            max_chars=max(1_000, int(max_chars)),
            on_consumed=consume_sources,
            store=store,
        )
        if jumped and include_function_calls:
            rendered = _fold_tool_output(rendered)
        return jump_prefix + rendered
    except Exception as e:  # noqa: BLE001 — tool results report, never raise
        return f"[read_conversation error] {type(e).__name__}: {e}"


def _resolve_session_by_title_or_agent(
    store, needle: str, cur: str,
) -> tuple[str | None, str | None]:
    """Resolve an exact session title (case-insensitive) or saved Agent name."""
    from openprogram.runtime.conversation.peer_agents.addressing import (
        _session_meta,
        agents_named,
    )
    wanted = needle.strip().casefold()
    if not wanted:
        return None, None
    try:
        rows = store.list_sessions(limit=500, include_archived=True) or []
    except Exception:
        rows = []
    matches = [
        r for r in rows
        if not r.get("agent_trial")
        and str(r.get("title") or "").strip().casefold() == wanted
    ]
    if len(matches) == 1:
        return str(matches[0]["id"]), None
    if len(matches) > 1:
        ids = ", ".join(str(m["id"]) for m in matches[:10])
        return None, (
            f"[read_conversation error] multiple sessions match title {needle!r} "
            f"({ids}); pass the session_id."
        )
    try:
        agents = agents_named(needle)
    except Exception:
        agents = []
    if agents:
        agent_rows = []
        for spec in agents:
            for r in store.list_sessions(limit=500, agent_id=spec.id, include_archived=True) or []:
                meta = r if r.get("old_form") else _session_meta(store, r.get("id")) or r
                if not meta.get("agent_trial") and r.get("id") != cur:
                    agent_rows.append(meta)
        if len(agent_rows) == 1:
            return str(agent_rows[0]["id"]), None
        if len(agent_rows) > 1:
            ids = ", ".join(str(m["id"]) for m in agent_rows[:10])
            return None, (
                f"[read_conversation error] Agent {needle!r} has several "
                f"conversations ({ids}); pass the session_id."
            )
    return None, None


def _execution_result(ident: str) -> str | None:
    """An execution id's result, as job_output gave it (which this replaced
    for the model); None when ``ident`` is not an execution."""
    try:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.conversation.peer_agents.addressing import _session_meta
        if _session_meta(default_db(), ident) is not None:
            return None
        from openprogram.runtime.jobs import get_runner
        if get_runner().get_job(ident) is None:
            return None
        from openprogram.programs.tools.agents.agent.job_output.job_output import _job_output_impl
        out = _job_output_impl(ident, block=False)
    except Exception:
        return None
    if isinstance(out, str):
        text = out
    else:
        text = "\n".join(getattr(part, "text", "") for part in out.content)
    if text.startswith("[job_output error]"):
        text = "[read_conversation error]" + text[len("[job_output error]"):]
    return text


