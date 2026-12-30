"""Shaping a loaded branch into transcript rows: spawn origins, compaction rows, runtime cards."""
from __future__ import annotations

from openprogram.state.store.session.unread import UnreadDict, copied
from openprogram.state.store.session.reading.parts import arguments_of, call_of


def _lookup_session_title(session_id: str, db=None) -> str | None:
    if not session_id:
        return None
    try:
        if db is None:
            from openprogram.runtime.context.session_database import default_db

            db = default_db()
        get_meta = getattr(db, "get_session_meta", None)
        meta = get_meta(session_id) if callable(get_meta) else db.get_session(session_id)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(meta, dict):
        return None
    title = meta.get("title")
    return title.strip() if isinstance(title, str) and title.strip() else None


def _infer_session_id(session_id: str | None, *collections: list[dict] | None) -> str | None:
    if isinstance(session_id, str) and session_id:
        return session_id
    for rows in collections:
        for row in rows or ():
            if isinstance(row, dict):
                sid = row.get("session_id")
                if isinstance(sid, str) and sid:
                    return sid
    return None


def _annotate_spawn_origin(
    graph: list[dict],
    messages: list[dict] | None = None,
    *,
    session_id: str | None = None,
    db=None,
) -> None:
    """Attach ``spawned_from`` to each ``source=agent_spawn`` user msg
    that's the root of a sub-branch.

    The field is a dict ``{caller_id, session_id?, label}`` pointing at
    the turn (local or cross-session) that produced the branch so the
    frontend can render a "Spawned from" card with a navigation button.
    """
    eff_sid = _infer_session_id(session_id, messages, graph)
    by_id = {n.get("id"): n for n in graph if n.get("id")}
    raw_by_id = {m.get("id"): m for m in (messages or ()) if isinstance(m, dict) and m.get("id")}
    for attach in graph:
        if attach.get("function") != "attach":
            continue
        tip = attach.get("attach_ref")
        caller = attach.get("predecessor") or attach.get("caller")
        if not tip or tip not in by_id or not caller or caller == "ROOT":
            continue
        # Walk predecessor up from the tip to the sub-branch's
        # ``source=agent_spawn`` root.
        cur: str | None = tip
        hops = 0
        sub_root = None
        seen: set[str] = set()
        while cur and cur not in seen and hops < 500:
            seen.add(cur)
            hops += 1
            n = by_id.get(cur) or {}
            if (n.get("source") == "agent_spawn"
                    and n.get("role") == "user"):
                sub_root = n
                break
            p = n.get("predecessor")
            if not p:
                break
            cur = p
        if not sub_root:
            continue
        sub_root["spawned_from"] = {
            "caller_id": caller,
            "label": (attach.get("attach_label") or "").strip() or None,
        }
    labels: dict[str, str] = {}
    if messages:
        from openprogram.state.store.session.graph.branches import (
            _extract_attach_job_id,
            _extract_attach_label,
        )
        for m in messages:
            job_id = _extract_attach_job_id(m)
            label = _extract_attach_label(m)
            if job_id and label:
                labels[f"{job_id}_user"] = label
    remote_titles: dict[str, str | None] = {}
    for n in graph:
        if n.get("source") != "agent_spawn" or n.get("role") != "user":
            continue
        raw_msg = raw_by_id.get(n.get("id")) or {}
        remote_sid = (
            n.get("spawn_remote_session")
            or n.get("spawned_from_session")
            or raw_msg.get("spawned_from_session")
        )
        is_cross_session = bool(n.get("spawn_remote")) or (
            isinstance(remote_sid, str)
            and bool(remote_sid)
            and (not eff_sid or remote_sid != eff_sid)
        )
        if is_cross_session and isinstance(remote_sid, str) and remote_sid:
            raw_caller_id = (
                n.get("spawn_remote_id")
                or raw_msg.get("caller")
                or (n.get("caller") if n.get("caller") and n.get("caller") != "ROOT" else None)
                or remote_sid
            )
            if remote_sid not in remote_titles:
                remote_titles[remote_sid] = _lookup_session_title(remote_sid, db=db)
            remote_label = (
                remote_titles[remote_sid]
                or labels.get(n.get("id") or "")
                or (n.get("branch_name") or raw_msg.get("branch_name") or "").strip()
                or None
            )
            n["spawned_from"] = {
                "caller_id": str(raw_caller_id),
                "session_id": remote_sid,
                "label": remote_label,
            }
            continue
        if n.get("spawned_from") or n.get("predecessor"):
            continue
        caller = n.get("caller")
        if not caller or caller == "ROOT":
            continue
        if caller in by_id:
            n["spawned_from"] = {
                "caller_id": caller,
                "label": labels.get(n.get("id") or "")
                or (n.get("branch_name") or "").strip() or None,
            }


def _spawning_call_description(root: dict, caller: str, messages: list[dict]) -> str | None:
    """The ``description`` of the ``agent`` call that started a branch.

    The attach row naming the branch is written when the call returns; a
    run stopped mid-call never writes one, so the call itself names it.
    The call is the caller's ``agent`` row whose prompt opened the branch,
    or its only one.
    """
    calls = []
    for m in messages:
        if m.get("caller") != caller or m.get("role") != "tool":
            continue
        call = call_of(m)
        if "agent" in (m.get("function"), call.name) and (arguments := arguments_of(call.seen_input)):
            calls.append(arguments)
    prompt = str(root.get("content") or "").strip()
    match = next((a for a in calls if str(a.get("prompt") or "").strip() == prompt), None)
    if match is None and len(calls) == 1:
        match = calls[0]
    description = (match or {}).get("description")
    return description.strip() if isinstance(description, str) and description.strip() else None


def _spawned_branch(
    head: str | None,
    messages: list[dict],
    *,
    session_id: str | None = None,
    db=None,
    calls_of=None,
) -> dict | None:
    """Where a sub-agent branch came from, when the head is on one.

    The transcript's way back (the sub-agent banner) needs the branch's
    spawn root and the conversation it was spawned from. A bounded load
    ships no graph, so the server names them: ``back_target`` is the
    newest conversation tip below the spawning reply, the main view the
    user left. ``calls_of(reply id)`` gives a reply's calls when
    ``messages`` leaves them out.
    """
    eff_sid = _infer_session_id(session_id, messages)
    by_id = {m.get("id"): m for m in messages if m.get("id")}

    def conversational(m: dict) -> bool:
        return (
            m.get("role") in ("user", "assistant")
            and m.get("display") != "root"
            # A runtime user row is a scheduled turn (an agent's notice)
            # the conversation continues through.
            and (m.get("display") != "runtime" or m.get("role") == "user")
            and not m.get("function")
            and not isinstance(m.get("covers_ids"), list)
        )

    def is_remote_spawn_root(m: dict | None) -> bool:
        if not isinstance(m, dict) or m.get("source") != "agent_spawn" or m.get("role") != "user":
            return False
        rsid = m.get("spawned_from_session") or m.get("spawn_remote_session")
        return bool(m.get("spawn_remote")) or (
            isinstance(rsid, str) and bool(rsid) and (not eff_sid or rsid != eff_sid)
        )

    root, seen = by_id.get(head), set()
    while (
        root is not None
        and not is_remote_spawn_root(root)
        and root.get("predecessor") in by_id
        and root.get("id") not in seen
    ):
        seen.add(root.get("id"))
        root = by_id[root["predecessor"]]
    if root is None or root.get("source") != "agent_spawn" or root.get("role") != "user":
        return None
    children: dict[str, list[dict]] = {}
    for m in messages:
        parent = m.get("predecessor")
        if parent and conversational(m):
            children.setdefault(parent, []).append(m)
    first_reply = next(
        (m["id"] for m in children.get(root["id"], []) if m.get("role") == "assistant"),
        None,
    )
    remote_sid = root.get("spawned_from_session") or root.get("spawn_remote_session")
    if isinstance(remote_sid, str) and remote_sid and (not eff_sid or remote_sid != eff_sid):
        raw_caller = root.get("spawn_remote_id") or root.get("caller")
        caller = str(raw_caller) if isinstance(raw_caller, str) and raw_caller and raw_caller != "ROOT" else ""
        remote_title = _lookup_session_title(remote_sid, db=db)
        return {
            "root_id": root["id"],
            "caller_id": caller,
            "caller_head_id": caller,
            "caller_session_id": remote_sid,
            "back_target": caller or remote_sid,
            "first_reply": first_reply,
            "label": remote_title or (root.get("branch_name") or "").strip() or None,
        }
    caller = root.get("caller")
    if not caller or caller == "ROOT" or caller not in by_id:
        return None

    def stamp(m: dict) -> float:
        value = m.get("created_at") or m.get("timestamp") or 0
        return float(value) if isinstance(value, (int, float)) else 0.0

    back, hops = caller, set()
    while back in children and back not in hops:
        hops.add(back)
        back = max(children[back], key=stamp)["id"]
    label = None
    from openprogram.state.store.session.graph.branches import (
        _extract_attach_job_id,
        _extract_attach_label,
    )
    for m in messages:
        job_id = _extract_attach_job_id(m)
        if job_id and f"{job_id}_user" == root["id"]:
            label = _extract_attach_label(m)
            break
    if label is None:
        label = _spawning_call_description(root, caller, messages if calls_of is None else calls_of(caller))
    return {
        "root_id": root["id"],
        "caller_id": caller,
        "back_target": back,
        "first_reply": first_reply,
        "label": label or (root.get("branch_name") or "").strip() or None,
    }


def _ordered_fn_run_siblings(
    by_id_all: dict,
    siblings_by_pred: dict,
    mid_,
    norm_pred,
) -> list:
    """Return fn-run sibling ids in timestamp and source order."""
    try:
        src = by_id_all.get(mid_)
    except TypeError:
        return []
    if not isinstance(src, dict):
        return []
    try:
        sibs = siblings_by_pred.get(norm_pred(src), ())
    except TypeError:
        return []
    ordered = sorted(
        sibs, key=lambda item: (item[0].get("created_at") or 0, item[1])
    )
    return [item[0].get("id") for item in ordered]


def splice_compaction_event_rows(
    shown: list[dict],
    graph: list[dict],
    all_msgs: list[dict] | None = None,
) -> list[dict]:
    """Rebuild the UI-only compaction card from the active summary node.

    One ``slot=card`` row for the summary in effect, after the last
    covered message (the fold / boundary before the kept tail). It is
    built off ``conv['messages']`` so it never enters LLM context. A
    superseded summary gets no row, and nothing marks the moment a
    compaction ran. Its count, sizes and time stay on the summary node, for
    logs; no interface shows them.

    Only a summary of the shown branch gets its card: one whose covered
    segment lies wholly on it, the rule ``render_context`` uses to put a
    summary in a branch's context. A branch forked inside the covered
    range, or beside it, was never compacted.
    """
    by_id = {m.get("id"): m for m in (all_msgs or [])}
    index = {m.get("id"): i for i, m in enumerate(shown)}
    on_branch: set = set()
    for m in shown:
        mid = m.get("id")
        while mid and mid not in on_branch:
            on_branch.add(mid)
            mid = (by_id.get(mid) or {}).get("predecessor")
    inserts: list[tuple[int, dict]] = []

    for n in graph:
        if not n.get("id") or n.get("superseded_summary"):
            continue
        if not (isinstance(n.get("covers_ids"), (list, tuple)) and n["covers_ids"]):
            continue
        src = by_id.get(n.get("id")) or {}
        raw = src.get("covers_ids")
        covers = (
            [str(c) for c in raw if c]
            if isinstance(raw, (list, tuple)) and raw
            else [str(c) for c in n["covers_ids"] if c]
        )
        if not covers or not all(c in on_branch for c in covers):
            continue
        n_cov = src.get("summarised_count")
        if not isinstance(n_cov, int):
            n_cov = n.get("summarised_count")
        if not isinstance(n_cov, int):
            n_cov = len(covers)
        cover_set = set(covers)
        cov_at = [index[cid] for cid in covers if cid in index]
        fold = (max(cov_at) + 1) if cov_at else next(
            (i for i, m in enumerate(shown)
             if m.get("id") and m.get("id") not in cover_set),
            0,
        )
        content = src.get("content") or n.get("preview") or ""
        if not content:
            from openprogram.runtime.context.compaction.epoch import is_epoch_v2, render_epoch_v2

            if is_epoch_v2(src):
                content = render_epoch_v2(src, epoch_id=str(n["id"]))
        tokens_before = src.get("tokens_before")
        if not isinstance(tokens_before, int):
            tokens_before = n.get("tokens_before")
        tokens_after = src.get("tokens_after")
        if not isinstance(tokens_after, int):
            tokens_after = n.get("tokens_after")
        card_row: dict = {
            "id": f"{n['id']}_card",
            "role": "system",
            "kind": "compaction",
            "slot": "card",
            "summarised_count": n_cov,
            "covers_ids": covers,
            "content": content,
            "timestamp": (
                src.get("compacted_at") or n.get("compacted_at")
                or n.get("created_at") or src.get("created_at")
                or src.get("timestamp")
            ),
        }
        if isinstance(tokens_before, int):
            card_row["tokens_before"] = tokens_before
        if isinstance(tokens_after, int):
            card_row["tokens_after"] = tokens_after
        inserts.append((fold, card_row))

    if not inserts:
        return shown
    inserts.sort(key=lambda x: x[0], reverse=True)
    out = list(shown)
    for i, row in inserts:
        out.insert(i, row)
    return out


def _is_top_function_run(m: dict, by_id: dict[str, dict]) -> bool:
    """True if ``m`` is a top-level Agent method ENTRY node — the
    root of one complete run (manual /run, fn-form, welcome button, or a
    retry sibling), NOT an internal sub-call of another function.

    The discriminator is the ``caller`` (sub-call) edge, NOT the
    ``predecessor`` (conversation) edge:

    * an INTERNAL sub-call (gui_step, plan_next_action, a self-recursion)
      has ``caller`` pointing at another code/tool node — it belongs
      inside that function's Execution DAG, never a standalone card.
    * a TOP-LEVEL run has an empty / ROOT caller. Its place on the chain
      comes from ``predecessor`` (a new run chains off the head)
      or a shared fork point (a retry). A code node whose predecessor is
      ANOTHER code node is therefore still a top-level run — the NEXT run
      chained after the previous one — not a sub-call.

    Shared with ``_rebuild_runtime_cards`` so the version switcher counts
    exactly the nodes that render as Function-call cards.
    """
    if m.get("role") not in ("tool", "code"):
        return False
    caller = m.get("caller") or ""
    if caller in ("", "ROOT"):
        return True
    crole = (by_id.get(caller) or {}).get("role")
    # caller is another code/tool node → internal sub-call.
    return crole not in ("tool", "code")


def _runtime_card(m: dict, tree) -> dict:
    """A top-level Agent method's code node as the Function-call card the live runtime shows."""
    # Errored fn-form code nodes persist metadata.status="error", which
    # _node_to_msg surfaces as m["status"] (no is_error key exists on the
    # dict). Read the real landed status first; keep is_error only as a
    # legacy fallback.
    status = m.get("status") or ("error" if m.get("is_error") else "done")
    card = copied(m)
    card.update({
        "role": "assistant",
        "type": "status",
        "display": "runtime",
        "function": m.get("function") or "",
        "status": status,
        "context_tree": tree,
        # Top-level card: no assistant parent, so the row stays on the main
        # list instead of folding into an LLM bubble's runtimeChildren.
        "predecessor": "",
    })
    if not (isinstance(card, UnreadDict) and card.unread("content")):
        card["content"] = m.get("content") or ""
    return card


def _rebuild_runtime_cards(
    chain: list[dict], all_msgs: list[dict], session_id: str, *, with_trees: bool = True,
) -> list[dict]:
    """Turn a manually-invoked Agent method's code node into the
    same Function-call card the live runtime shows.

    A top-level code node (``predecessor`` is ROOT / an anchor / anything
    that is not an LLM reply) is the root of one Agent method call.
    On refresh it arrives as a bare ``role="tool"`` row whose parent is
    not an assistant, so ``aggregate_tool_messages`` can't fold it — the
    projection would draw it as a ``role="system"`` text blob instead of a
    card. Rebuild it into a ``{role:"assistant", display:"runtime",
    function, content, context_tree}`` row (the shape the projection
    draws as a function run), and drop its nested sub-nodes
    (gui_step / plan_next_action / internal LLM …) so they collapse into
    the card's context_tree instead of spilling into the chat stream.
    """
    by_id = {m.get("id"): m for m in all_msgs}

    def _is_top_code(m: dict) -> bool:
        if m.get("role") != "tool":
            return False
        # Top-level = a run entry, keyed on the CALLER (sub-call) edge:
        # every top-level run (fresh, chained, or retry) has an empty /
        # ROOT caller and carries its chain position in
        # the predecessor field. Internal sub-calls (gui_step, conclusion,
        # plan_next_action, self-recursion) have caller pointing at
        # another code/tool node — they live in the card's Execution DAG,
        # never a standalone card. See _is_top_function_run (same rule).
        return _is_top_function_run(m, by_id)

    # Collect each top code node's INTERNAL sub-calls (via the CALLER
    # edge) so they don't render as separate rows — they live in the
    # card's context_tree. Sub-calls hang off ``caller`` (a code/tool
    # node), NOT ``predecessor``: a node whose predecessor points at a
    # code node is the NEXT top-level run chained/forked after it (a
    # sibling run), which must keep its OWN card — walking predecessor
    # here would swallow it. Anything that is itself a top-level fn-run
    # is never treated as a descendant.
    by_id_full = {m.get("id"): m for m in all_msgs}
    children_of: dict[str, list[str]] = {}
    for m in all_msgs:
        if m.get("role") == "user":
            continue
        if _is_top_function_run(m, by_id_full):
            continue  # a run entry is never someone's internal sub-call
        c = m.get("caller") or ""
        if c and c != "ROOT":
            children_of.setdefault(c, []).append(m.get("id"))

    def _descendants(root_id: str) -> set[str]:
        seen: set[str] = set()
        stack = list(children_of.get(root_id, []))
        while stack:
            cid = stack.pop()
            if cid in seen:
                continue
            seen.add(cid)
            stack.extend(children_of.get(cid, []))
        return seen

    from openprogram.runtime.execution.projections.dag import build_exec_dag_by_id

    drop: set[str] = set()
    out: list[dict] = []
    for m in chain:
        mid = m.get("id")
        if mid in drop:
            continue
        if _is_top_code(m):
            # Anchor the context_tree on this code node's own id, not on
            # (name, caller=ROOT). The latter is "last match wins", so
            # calling one function twice in a session would resolve both
            # cards to the most recent invocation's subtree. By-id gives
            # each card its own subtree.
            card = _runtime_card(m, build_exec_dag_by_id(session_id, mid) if with_trees else None)
            out.append(card)
            drop |= _descendants(mid)
            continue
        out.append(m)
    return out
