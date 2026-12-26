"""
Per-session persistence — a thin facade over SessionStore.

The single source of truth is SessionStore (``openprogram/state/store``): one
record per session in ``<state>/conversations/<session_id>/``,
addressed by ``session_id`` alone. Everything here just forwards to
``default_db()``.

History note: this module used to model "sessions belong to agents"
and kept a parallel on-disk tree at
``~/.openprogram/agents/<agent_id>/sessions/<session_id>/`` (the SQLite
era). That tree is dead — SessionStore never wrote to it — yet the old
code still created/removed those ghost dirs and scanned them to
"resolve" an agent_id. That scanning is exactly what left orphan
sessions un-deletable. It's all gone now: ``agent_id`` is just a
metadata tag stored in the session's meta, never a locator.
"""

from __future__ import annotations

from collections import Counter
from itertools import chain, repeat
from typing import Optional

from openprogram.state.store.session.nodes import WITHIN_CALL
from openprogram.state.store.session.reading.parts import blocks_of, call_of, caller_of, fact_of, input_text, parsed_once


# ---------------------------------------------------------------------------
# Meta + messages
# ---------------------------------------------------------------------------

def save_meta(agent_id: str, session_id: str, meta: dict) -> None:
    """Persist conversation metadata into SessionStore.

    ``agent_id`` is stored as a metadata tag (not a locator). The
    session is keyed by ``session_id`` alone.
    """
    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    meta_fields = dict(meta)
    meta_fields.pop("id", None)
    meta_fields.pop("agent_id", None)
    # HEAD has exactly one writer — SessionStore.set_head
    # (context/compaction.md §5). Meta saves must never smuggle a
    # possibly-stale head value over it, whatever the caller passed.
    meta_fields.pop("head_id", None)
    # `session_id` in meta is the LLM runtime's session identifier, not
    # the SessionStore primary key. Rename it before forwarding so the
    # **kwargs expansion doesn't collide with update_session's first
    # positional parameter (also called `session_id`).
    if "session_id" in meta_fields:
        meta_fields["llm_session_id"] = meta_fields.pop("session_id")
    if db.get_session(session_id) is None:
        db.create_session(session_id, agent_id, **meta_fields)
    else:
        db.update_session(session_id, agent_id=agent_id, **meta_fields)




# ---------------------------------------------------------------------------
# Whole-conversation I/O
# ---------------------------------------------------------------------------

def list_sessions(agent_id: str = "") -> list[tuple[str, str]]:
    """Return ``[(agent_id, session_id), ...]`` from SessionStore.

    With ``agent_id`` empty (default) every session is listed; pass a
    specific agent_id to filter by that metadata tag.
    """
    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    rows = db.list_sessions(agent_id=agent_id or None, limit=10_000,
                            include_archived=True)
    return [(r.get("agent_id") or "", r["id"]) for r in rows]


def load_session(agent_id: str, session_id: str) -> Optional[dict]:
    """Return the conversation state dict (meta + messages) by session_id.

    ``agent_id`` is accepted for call-site compatibility but is NOT used
    as a filter: the session is the source of truth, addressed by
    ``session_id`` alone. (The old ``agent_id`` mismatch → None check
    silently hid sessions whose meta had an empty/legacy agent_id.)

    Messages are *aggregated* before returning: each ``role="tool"``
    message is attached to its parent assistant under a ``tool_calls``
    array. ``legacy-conv-map.ts`` renders that shape directly.

    Only the ACTIVE branch is returned. A session's DAG can hold several
    sibling branches (retries / edits / forks); the head marks which one
    is current. Returning every node would leak abandoned branches into
    whatever consumes ``messages`` — the CLI turn history fed to the
    model, ``/copy``'s "last assistant", the restored ``_sessions``
    cache. We filter the aggregated set to the head's branch so all
    surfaces agree on "this conversation" the way the web chat does.
    """
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.context.git import active_branch_chain, head_or_tip
    db = default_db()
    sess = db.get_session(session_id)
    if sess is None:
        return None

    raw_messages = db.get_messages(session_id)
    messages = aggregate_tool_messages(raw_messages)
    head = sess.get("head_id") or head_or_tip(sess, messages)
    try:
        branch_ids = [
            m.get("id") for m in (db.get_branch(session_id, head) or [])
        ]
    except Exception:
        branch_ids = []
    messages = active_branch_chain(messages, branch_ids, head)
    result = dict(sess)
    result["id"] = session_id
    result["messages"] = messages
    return result


def aggregate_tool_messages(messages: list[dict]) -> list[dict]:
    """Fold ``role="tool"`` rows into their parent assistant message.

    The SessionDB stores each tool call as a standalone ``role="tool"``
    row whose ``caller`` points at the assistant message that issued
    the call — "who invoked me" is the sub-call edge, never the
    conversation chain (dag/overview.md §3). The chat UI wants
    assistant messages to carry their tool calls inline so refresh
    sees the same shape as the live WS stream. The states of the calls
    (``call_states`` on a reply's row) go onto its blocks.

    The output preserves message order; tool entries are not
    dropped — they only disappear from the top-level list if they
    successfully fold into a parent. Orphans (no matching parent)
    stay where they are so the UI can still render them.
    """
    if not messages:
        return messages

    # Index assistant ids → message dict for O(1) attach.
    parents: dict[str, dict] = {}
    for m in messages:
        if m.get("role") == "assistant" and m.get("id"):
            parents[m["id"]] = m

    out: list[dict] = []
    late: dict[str, list[tuple[str | None, dict]]] = {}
    folded: dict[str, list] = {}
    unreplaced: dict[str, dict] = {}
    for m in messages:
        if m.get("role") == "tool":
            parent = parents.get(caller_of(m))
            if parent is not None and m.get(WITHIN_CALL):
                # It ran inside one of the reply's calls and is drawn there
                # (``transcript/children.py``), not as one more call.
                continue
            if parent is not None:
                call = call_of(m)
                tool_call = {
                    "tool_call_id": m.get("id", ""),
                    "tool": m.get("function") or "",
                    "input": input_text(call.seen_input),
                    "result": m.get("content", ""),
                    "is_error": bool(m.get("is_error")),
                    "state": call.status,
                }
                provider_id = call.id
                calls = folded.get(parent["id"])
                if calls is None:
                    # A reply's stored list can be the node cache's own
                    # object, so folding works on a copy.
                    calls = folded[parent["id"]] = list(parent.get("tool_calls") or [])
                    parent["tool_calls"] = calls
                    unreplaced[parent["id"]] = _call_positions(calls)
                positions = unreplaced[parent["id"]].get(provider_id) if provider_id else None
                if positions:
                    calls[positions.pop()] = tool_call
                else:
                    calls.append(tool_call)
                late.setdefault(parent["id"], []).append((provider_id, tool_call))
                continue  # don't emit a top-level entry
        out.append(m)

    # A reply's parts and the frame it reflects go where the readers of a
    # row look for them, however the reply is stored.
    for m in out:
        if m.get("role") != "assistant":
            continue
        with parsed_once():
            blocks, stream_seq = blocks_of(m), fact_of(m, "stream_seq")
        if stream_seq:
            # The last stream frame a still-running reply's content
            # reflects; the client applies only later frames on top.
            m["stream_seq"] = stream_seq
        states = m.pop("call_states", ())
        if blocks:
            blocks = [{**block, **state} if state else block for block, state in zip(blocks, chain(states, repeat(None)))]
            # Blocks are frozen when the turn ends. A call attached later,
            # such as a delivered self-update result, exists only as a row.
            tool_blocks = [b for b in blocks if b.get("type") == "tool"]
            recorded = {b.get("tool_call_id") for b in tool_blocks}
            # An old block and its row can both lack an id; the name pairs them.
            unnamed = Counter(b.get("tool") for b in tool_blocks if not b.get("tool_call_id"))
            attached = []
            for call_id, call in late.get(m["id"], ()):
                if call_id is None and unnamed[call["tool"]] > 0:
                    unnamed[call["tool"]] -= 1
                elif call_id is None or call_id not in recorded:
                    attached.append({"type": "tool", **call})
            m["blocks"] = [*blocks, *attached]

    return out


def rows_beside_calls(messages: list[dict]) -> list[dict]:
    """The rows ``aggregate_tool_messages`` leaves at the top level, as they
    are: for a reader of the shape, who needs no reply's calls or blocks."""
    parents = {m["id"] for m in messages if m.get("role") == "assistant" and m.get("id")}
    return [m for m in messages if m.get("role") != "tool" or caller_of(m) not in parents]


def _call_positions(calls: list) -> dict[str, list[int]]:
    """Where each stored call id sits, earliest position last.

    A row replaces its stored call once and then carries the row's own id, so
    a match pops its position and a repeated id reaches the next stored call.
    """
    positions: dict[str, list[int]] = {}
    for index in range(len(calls) - 1, -1, -1):
        call = calls[index]
        call_id = call.get("tool_call_id") if isinstance(call, dict) else None
        if isinstance(call_id, str):
            positions.setdefault(call_id, []).append(index)
    return positions


def delete_session(agent_id: str, session_id: str) -> None:
    """Destroy a session by id. ``agent_id`` is ignored (kept only for
    call-site compatibility); SessionStore deletes by ``session_id``."""
    from openprogram.runtime.context.session_database import default_db
    default_db().delete_session(session_id)


def resolve_agent_for_conv(session_id: str) -> Optional[str]:
    """The agent_id tag stored in this session's meta, or None.

    Used by ``cli attach`` / the webui's delete fallback to learn which
    agent a session belongs to. Reads the metadata tag from SessionStore
    (the old version scanned ghost per-agent dirs on disk and could not
    see store-native sessions at all)."""
    from openprogram.runtime.context.session_database import default_db
    sess = default_db().get_session(session_id)
    return (sess.get("agent_id") or None) if sess else None
