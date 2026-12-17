"""Which nodes of a session a call can see.

A pure reading of the stored graph: the branch a head is on (its
``predecessor`` chain), what hangs off that branch (``caller``), how much of
a function shows (``metadata.expose``), and which summary stands in for
compacted turns. ``render_context`` puts them together and returns the ids a
model call reads, in order.

The rules belong to the record. A context engine decides how these nodes
become messages and how to make them fit; it does not decide which ones a
call can see, so they live with the node schema, below every engine.
"""

from __future__ import annotations

import os
from typing import Optional

from openprogram.state.store.session.nodes import WITHIN_CALL, Graph, is_spawn_branch_root
from openprogram.state.store.session.reading.summaries import active_summary_for_chain, summary_covers_ids

VALID_EXPOSE = ("io", "llm", "full", "hidden")


def default_expose() -> str:
    """How much of a function its caller sees when the function doesn't say.

    ``OPENPROGRAM_EXPOSE_DEFAULT`` (io|llm|full|hidden) moves it, for
    ablating how much of a function's internals the caller's context
    should see. An unrecognised value falls back to ``"io"`` rather than
    raising — a bad env var must not break every import in the process.
    """
    val = (os.environ.get("OPENPROGRAM_EXPOSE_DEFAULT") or "").strip().lower()
    return val if val in VALID_EXPOSE else "io"


def _is_root(graph: Graph, node_id: str) -> bool:
    """The session ROOT node (§2): ``metadata.display == "root"``."""
    n = graph.nodes.get(node_id)
    return bool(n is not None and (n.metadata or {}).get("display") == "root")


def render_spine(graph: Graph, head_id: str) -> list[str]:
    """The predecessor chain from ``head_id`` back to its branch
    terminus, oldest first (dag/overview.md §3 read invariant).

    Pure edge walk: no caller fallback, no seq stitching. A node whose
    ``predecessor`` is missing terminates the walk — spawn roots
    (``predecessor=None``, §4) therefore stop the spine at the spawn
    root and never leak into the parent branch via ``caller``. The
    ``"ROOT"`` sentinel (session first node / explicit root fork) is not
    a real node id and terminates too.
    """
    out: list[str] = []
    seen: set[str] = set()
    cur: Optional[str] = head_id
    while cur and cur in graph.nodes and cur not in seen:
        seen.add(cur)
        out.append(cur)
        cur = graph.nodes[cur].predecessor
    out.reverse()
    return out


def render_path(graph: Graph, head_id: str) -> list[str]:
    """Every node admitted by the §6 membership rule, in seq order.

    > A node is rendered iff its nearest ROOT-level ancestor (walking
    > ``caller`` edges upward) lies on the predecessor chain of
    > ``head_id``.

    Implemented as the mirror image: take the spine (:func:`render_spine`)
    and expand each spine node's caller-subtree. Same set, one pass, and
    it never has to walk a node that will be discarded. ``seq`` plays no
    part in the selection — only in the final ordering.

    ROOT is the one node whose caller-subtree is NOT expanded. Every
    top-level conversational node carries ``caller="ROOT"`` (§3: caller
    makes top-level nodes converge onto ROOT so the graph stays
    connected), so expanding ROOT would re-admit every sibling branch in
    the session and dissolve branch isolation. A ROOT-level node is its
    own nearest ROOT-level ancestor; ROOT itself is never one.

    Spawn-branch roots (``metadata.spawn_branch_root``) are likewise not
    entered via the ``caller`` edge: a spawn branch is its own
    conversation whose result flows back through the return value /
    attach pointer, so its internals never render into the spawning
    branch's context. Without this, a Goal working agent could read the
    judge's spawned instructions and verdicts from its own DAG history.
    The exclusion is directional — rendering *from* a head inside the
    spawn branch still sees the branch itself via the spine.
    """
    spine = render_spine(graph, head_id)
    if not spine:
        return []
    children: dict[str, list[str]] = {}
    for n in graph.nodes.values():
        if n.caller:
            children.setdefault(n.caller, []).append(n.id)

    members: set[str] = set(spine)
    stack = list(spine)
    while stack:
        nid = stack.pop()
        if not _is_root(graph, nid):
            for cid in children.get(nid, ()):
                if cid in members:
                    continue
                child = graph.nodes.get(cid)
                if child is not None and is_spawn_branch_root(child.metadata):
                    continue
                members.add(cid)
                stack.append(cid)
    return [n.id for n in graph if n.id in members]


def close_causal_ids(
    graph: Graph,
    ordered_ids: list[str],
    selected_ids: set[str],
    *,
    excluded: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    """Ensure every kept ``code`` node retains its un-excluded ``llm`` owner
    from ``ordered_ids``, and drop ``code`` nodes whose ancestor was excluded.
    Returns ids in ``ordered_ids`` order.
    """
    present = set(ordered_ids)
    kept = set(selected_ids)
    if excluded:
        for nid in list(kept):
            cur = nid
            seen: set[str] = set()
            while cur and cur not in seen:
                if cur in excluded:
                    kept.discard(nid)
                    break
                seen.add(cur)
                node = graph.nodes.get(cur)
                cur = node.caller if node is not None else None
    changed = True
    while changed:
        changed = False
        for nid in list(kept):
            node = graph.nodes.get(nid)
            if node is None or not node.is_code():
                continue
            caller_id = node.caller
            seen_chain: set[str] = {nid}
            while caller_id and caller_id not in seen_chain:
                seen_chain.add(caller_id)
                owner = graph.nodes.get(caller_id)
                if owner is None or caller_id in excluded:
                    break
                if owner.is_llm() and caller_id in present and caller_id not in kept:
                    kept.add(caller_id)
                    changed = True
                caller_id = owner.caller
    return [nid for nid in ordered_ids if nid in kept]


def render_context(
    graph: Graph,
    *,
    head_id: Optional[str] = None,
    head_seq: Optional[int] = None,
    frame_entry_seq: int = -1,
    render_range: Optional[dict] = None,
) -> list[str]:
    """Pick the ids that go into the next LLM call's ``reads``.

    Pure function over a Graph + a few parameters. No ContextVar
    access, no disk writes, no mutation of ``graph`` — the caller
    decides what "current frame" means.

    Membership is path-native (dag/overview.md §6): a node enters the
    rendering iff its nearest ROOT-level ancestor along ``caller`` lies
    on ``head_id``'s predecessor chain, and the frame/expose rules
    admit it. Branch isolation is therefore a property of the walk;
    callers do no post-hoc set filtering.

    Args:
        graph:            the DAG to read from.
        head_id:          the branch tip. Its predecessor chain is the
                          spine; only spine nodes and their
                          caller-subtrees are candidates. Defaults to
                          the highest-seq node (``head_seq`` is applied
                          first, so the default head is the newest node
                          at or below the cap).
        head_seq:         ordering cap — drop candidates with
                          seq > head_seq. Not a selector; membership
                          comes from ``head_id``.
        frame_entry_seq:  seq value when the current ``Agent method``
                          started. Nodes with seq > frame_entry_seq are
                          "in-frame" (the function's own sub-calls);
                          nodes with seq <= frame_entry_seq are
                          "pre-frame". Use -1 (the default) for
                          top-level chat — that frame simply has no
                          pre-frame, and all nodes are in-frame.
        render_range:     ``{"callers": int, "subcalls": int}`` limits.
                          ``callers`` — caps pre-frame nodes (history
                            before this frame started); ``None``
                            (default) uncapped, ``0`` walls off prior
                            context, ``N`` keeps the last N nodes by
                            seq.
                          ``subcalls`` — caps in-frame nodes (what
                            happened since the frame started); ``-1``
                            (default) uncapped — the frame naturally
                            sees its own progress. Trimming a
                            sub-function's internals is done by that
                            sub-function's ``expose`` setting, not by
                            subcalls counting. Set ``N>=0`` only to
                            actively bound prompt size in a long loop.

    Visibility filtering (per-function ``metadata.expose``):
        ``io``   (default) — drop everything below the function; the
                  caller sees only its input/output. The frame and the
                  functions it runs in are still at work: of those, only
                  the direct llm Calls are dropped.
        ``llm``  — drop the function's own node and its direct code
                  sub-calls; the caller sees only its llm exchanges.
        ``full`` — drop nothing; internals fully visible.
        ``hidden`` — the function writes no node at all (the decorator
                  enforces this; nothing to filter here).

    What ran inside a call of the model (``nodes.WITHIN_CALL``: an Agent an
    ordinary tool asked, a Program that code ran) is dropped with all that is
    below it, whatever it exposes: the model read the call's result. Only the
    frame that runs there sees itself.

    Returns:
        Node ids in seq order (oldest first), ready to be the
        ``reads`` of the next LLM call.
    """
    if head_seq is None:
        head_seq = max((n.seq for n in graph.nodes.values()), default=-1)
    if head_seq < 0:
        return []
    if head_id is None:
        # Default head: the newest ROOT-level node at or below the cap
        # — i.e. the top-level chain tip. A sub-called node (caller set)
        # is never a branch tip: its predecessor is None, so it would
        # yield a one-node spine and drop the whole conversation. A
        # caller that knows its real branch tip passes head_id; this
        # fallback only serves single-branch graphs.
        candidates = [
            n for n in graph.nodes.values()
            if n.seq <= head_seq and n.id != "ROOT" and (not n.caller or n.caller == "ROOT")
        ]
        if not candidates:
            return []
        head_id = max(candidates, key=lambda n: n.seq).id
    if head_id not in graph.nodes:
        return []

    # callers_cap → caps pre-frame (history before the frame started).
    #   None = uncapped (the conversation stays fully visible).
    # subcalls_cap → caps in-frame (what happened since the frame
    #   started — earlier exec calls and direct sub-functions).
    #   DEFAULT -1 (uncapped). A frame naturally sees everything that
    #   happened inside it so far. Trimming a sub-function's internals
    #   is the job of that sub-function's ``expose`` setting, not of
    #   subcalls counting. Set N>=0 to actively trim to the N most
    #   recent in-frame nodes (e.g. to bound prompt size in a long loop).
    callers_cap: Optional[int] = None
    subcalls_cap: int = -1
    if isinstance(render_range, dict):
        cv = render_range.get("callers")
        if cv is not None:
            callers_cap = int(cv)
        sv = render_range.get("subcalls")
        if sv is not None:
            subcalls_cap = int(sv)

    # TODO(render_range): today render_range only expresses *distance*
    # — callers (how far up the conversation) and subcalls (how far
    # into the current frame). It cannot pin SPECIFIC nodes. A planned
    # but unimplemented extension: select particular functions/nodes by
    # name or position and force them into the prompt regardless of
    # distance, e.g. render_range={"pin": ["plan_next_action", ...]}
    # or an explicit node-id selector on runtime.exec. Until then a
    # function that needs a specific earlier result must thread it in
    # by hand via runtime.exec(content=[...]).

    # §6 membership: spine of head_id + each spine node's caller-subtree.
    # ``head_seq`` only trims the tail for ordering; it selects nothing.
    visible = [
        graph.nodes[nid] for nid in render_path(graph, head_id)
        if graph.nodes[nid].seq <= head_seq
    ]
    chain = visible

    # Expose filtering — how much of a function the caller's context
    # sees, set per-function via ``metadata.expose``:
    #   io   (default)  the function's own input/output; what happened
    #                   inside it is hidden.
    #   llm             the function's llm exchanges; its own
    #                   input/output node and its nested code
    #                   sub-calls are hidden.
    #   full            everything — input/output AND llm exchanges.
    #   hidden          the function writes no node at all (enforced
    #                   by the decorator, not here).
    io_owners: set[str] = set()
    llm_owners: set[str] = set()
    _fallback = default_expose()
    for n in chain:
        if n.is_code():
            ex = (n.metadata or {}).get("expose") or _fallback
            if ex == "io":
                io_owners.add(n.id)
            elif ex == "llm":
                llm_owners.add(n.id)

    # Compaction — segment substitution (context/compaction.md §3): if
    # the active summary's covered segment lies fully on this chain,
    # drop the segment (plus the caller subtrees hanging off it) and
    # admit the summary node at the segment's position. A chain that
    # does not contain the whole segment — a fork from inside the
    # covered range, a dead sibling of the same era — renders raw: its
    # context was never compacted.
    # Bound active summary search to ``head_seq`` so historical slices never
    # admit a summary written after the requested snapshot.
    summary = active_summary_for_chain(graph, (n.id for n in chain), max_seq=head_seq)
    elided: set[str] = set()
    splice_before: Optional[str] = None
    if summary is not None:
        seg = summary_covers_ids(summary) or []
        elided = set(seg)
        kids: dict[str, list[str]] = {}
        for n in chain:
            if n.caller:
                kids.setdefault(n.caller, []).append(n.id)
        stack = list(seg)
        while stack:
            for cid in kids.get(stack.pop(), ()):
                if cid not in elided:
                    elided.add(cid)
                    stack.append(cid)
        splice_before = seg[0]

    # The frame and the calls it runs in, up to its root: not yet a result to
    # anyone, so what they did so far is the frame's own progress.
    at_work: set[str] = set()
    if frame_entry_seq >= 0:
        cur = next((n for n in chain if n.seq == frame_entry_seq), None)
        while cur is not None and cur.id not in at_work:
            at_work.add(cur.id)
            cur = graph.nodes.get(cur.caller) if cur.caller else None

    inside: dict[str, bool] = {}

    def _inside_a_result(node_id: str) -> bool:
        """Whether a node happened in a call that the reader sees from outside."""
        walked: list[str] = []
        found = False
        cur = graph.nodes.get(node_id)
        while cur is not None and cur.id not in at_work:
            if cur.id in inside:
                found = inside[cur.id]
                break
            inside[cur.id] = False  # also ends the walk on a caller cycle
            walked.append(cur.id)
            if (cur.metadata or {}).get(WITHIN_CALL) or (cur.caller in io_owners and cur.caller not in at_work):
                found = True
                break
            cur = graph.nodes.get(cur.caller) if cur.caller else None
        inside.update(dict.fromkeys(walked, found))
        return found

    def _hidden(n) -> bool:
        if _inside_a_result(n.id):
            return True
        # io function at work: its llm exchanges are its own.
        if n.is_llm() and n.caller in io_owners:
            return True
        # llm function: hide its own input/output node and its nested
        # code sub-calls — only its llm exchanges survive.
        return n.id in llm_owners or (n.is_code() and n.caller in llm_owners)

    visible_kept = []
    for n in chain:
        if splice_before is not None and n.id == splice_before:
            visible_kept.append(summary)
        if n.id in elided:
            continue
        if _hidden(n):
            continue
        visible_kept.append(n)

    in_frame = [n for n in visible_kept if n.seq > frame_entry_seq]
    pre_frame_all = [n for n in visible_kept if n.seq <= frame_entry_seq]

    if callers_cap is not None:
        if callers_cap <= 0:
            pre_frame = []
        else:
            sliced = pre_frame_all[-callers_cap:]
            closed_pre_ids = close_causal_ids(
                graph,
                [n.id for n in pre_frame_all],
                {n.id for n in sliced},
            )
            closed_pre_set = set(closed_pre_ids)
            pre_frame = [n for n in pre_frame_all if n.id in closed_pre_set]
    else:
        pre_frame = pre_frame_all

    kept = pre_frame + in_frame

    # subcalls_cap: keep at most N in-frame nodes (most recent).
    # -1 (default) means uncapped — skip the trim entirely. Top-level
    # chat (frame_entry_seq == -1) is just a frame with no pre-frame;
    # it goes through the same path with no special-casing.
    if subcalls_cap >= 0:
        in_frame_ids = {n.id for n in in_frame}
        in_frame_kept = 0
        final: list = []
        for n in reversed(kept):
            if n.id in in_frame_ids:
                in_frame_kept += 1
                if in_frame_kept > subcalls_cap:
                    continue
            final.append(n)
        trimmed = list(reversed(final))
        if subcalls_cap > 0:
            # Close kept in-frame ``code`` calls over unhidden owning ``llm`` nodes
            # without pulling back nodes removed when ``subcalls_cap == 0``.
            closed_ids = close_causal_ids(
                graph,
                [n.id for n in kept],
                {n.id for n in trimmed},
            )
            closed_set = set(closed_ids)
            kept = [n for n in kept if n.id in closed_set]
        else:
            kept = trimmed

    return [n.id for n in kept]


__all__ = [
    "VALID_EXPOSE",
    "default_expose",
    "close_causal_ids",
    "render_spine",
    "render_path",
    "render_context",
]
