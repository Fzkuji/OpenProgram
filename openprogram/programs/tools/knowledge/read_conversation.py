"""The ``read_conversation`` tool implementation."""
from __future__ import annotations

from openprogram.programs._host.runtime import function
from openprogram.programs._authoring.helpers import current_session_id

_DESC = (
    "Read a branch transcript (turns & tool calls) or check an agent `execution_id` result/status. "
    "Defaults to current session; find IDs via `list_agents`."
)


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
) -> str:
    """Render a session branch as readable text.

    Args:
        session_id: Session/branch/agent or `execution_id` (empty = current).
        head_id: Branch tip `HEAD` (empty = active branch).
        start_turn: 1-based start (0 = first; negative = from end).
        end_turn: 1-based end (0 = last; -1 = last).
        include_function_calls: Include tool calls (default true).
        max_chars: Max output chars.
    """
    return _read_conversation_impl(
        session_id=session_id,
        head_id=head_id,
        start_turn=start_turn,
        end_turn=end_turn,
        include_function_calls=include_function_calls,
        max_chars=max_chars,
    )


def _read_conversation_impl(
    session_id: str = "",
    head_id: str = "",
    start_turn: int = 0,
    end_turn: int = 0,
    include_function_calls: bool = True,
    max_chars: int = 60000,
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
        return render_session_transcript(
            sid,
            head_id=head or None,
            start_turn=int(start_turn),
            end_turn=int(end_turn),
            include_function_calls=bool(include_function_calls),
            max_chars=max(1_000, int(max_chars)),
            on_consumed=consume_sources,
            store=store,
        )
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


