"""Target addressing for send_message: parse the ``to`` argument and
resolve branch names into ``(session_id, head_id)`` targets."""
from __future__ import annotations
import contextlib
import logging
import re

_log = logging.getLogger(__name__)


_ROLE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ROOM_OR_MACHINE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def parse_role_target(target: str) -> tuple[str, str] | None:
    """Parse ``@role`` -> ``("", "role")`` or ``<room>:@<role>`` -> ``("<room>", "role")``."""
    raw = (target or "").strip()
    if not raw:
        return None
    if raw.startswith("@"):
        role = raw[1:]
        if _ROLE_NAME_RE.fullmatch(role):
            return "", role
        return None
    if ":@" not in raw:
        return None
    room, _, role = raw.partition(":@")
    if (
        room
        and room.lower() != "new"
        and _ROOM_OR_MACHINE_RE.fullmatch(room)
        and _ROLE_NAME_RE.fullmatch(role)
    ):
        return room, role
    return None


def _is_configured_remote_machine(prefix: str) -> bool:
    try:
        from openprogram.host.machines import LOCAL_ID, get_machine
        machine = get_machine(prefix)
        return machine is not None and machine.id != LOCAL_ID
    except Exception:  # noqa: BLE001
        return False


def parse_machine_target(target: str) -> tuple[str, str] | None:
    """Parse ``<machine_id>:<target>`` when ``prefix`` names a remote machine rather than a local ref."""
    raw = (target or "").strip()
    if not raw or ":" not in raw or raw.startswith("@"):
        return None
    if raw == "new" or raw.startswith("new:"):
        return None
    if parse_role_target(raw) is not None:
        return None
    prefix, _, rest = raw.partition(":")
    if not prefix or not rest or rest.startswith("@"):
        return None
    if not _ROOM_OR_MACHINE_RE.fullmatch(prefix):
        return None
    if any(ch.isspace() for ch in rest):
        return None
    lowered = prefix.casefold()
    if lowered in {"local", "openprogram", "native"} or lowered in HARNESS_SESSION_SOURCES:
        return None
    if prefix.startswith(("local_", "exec_", "j_")) or literal_target(prefix) is not None:
        return None
    with contextlib.suppress(Exception):  # bare parsing works without an initialized store
        from openprogram.runtime.context.session_database import default_db
        if _session_meta(default_db(), prefix) is not None:
            return None
    remote_head = rest.partition(":")[0]
    if (
        remote_head.startswith("local_")
        or literal_target(remote_head) == "session"
        or _is_configured_remote_machine(prefix)
    ):
        return prefix, rest
    return None


def literal_target(value: str) -> str | None:
    """Classify a full generated ID before considering a title or branch alias."""
    identifier = value.strip().partition(":")[0]
    if re.fullmatch(r"(?:exec_(?:[0-9a-f]{32}|[0-9a-f]{64})|j_(?:[0-9a-f]{14}|[0-9a-f]{16}))", identifier):
        return "execution"
    if re.fullmatch(r"local_(?:[0-9a-f]{10}|[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})", identifier):
        return "session"
    return None


def _parse_to(to: str) -> tuple[str, str | None, str | None]:
    """Parse the ``to`` arg into (kind, session_id, head_id).

    kind ∈ {"existing", "spawn_syntax"}:
      * "SID:HEAD"          → ("existing", SID, HEAD)
      * "new" / "new:…"     → ("spawn_syntax", None, None) — the removed
                              spawn addressing; the caller reports "use
                              the agent tool" for these.
    """
    t = (to or "").strip()
    if t == "new" or t.startswith("new:"):
        return "spawn_syntax", None, None
    sid, _, head = t.partition(":")
    return "existing", sid or None, (head or None)


def _session_meta(db, session_id: str | None) -> dict | None:
    """Read session metadata in O(1) without loading history or churning cache."""
    if not session_id:
        return None
    getter = getattr(db, "get_session_meta", None)
    if callable(getter):
        meta = getter(session_id)
        if meta is not None:
            return meta
    lister = getattr(db, "listed_session", None)
    if callable(lister):
        listed = lister(session_id)
        if listed is not None:
            return listed
    if getter is None and lister is None:
        return db.get_session(session_id)
    return None


def _branch_node_ids(db, session_id: str, tip: str) -> set[str]:
    id_getter = getattr(db, "get_branch_ids", None)
    if callable(id_getter):
        return {str(nid) for nid in (id_getter(session_id, tip) or []) if nid}
    return {
        str(m.get("id"))
        for m in (db.get_branch(session_id, tip) or [])
        if isinstance(m, dict) and m.get("id")
    }


def _merged_by_reply(db, session_id: str, node_id: str, tip: str) -> bool:
    """Whether a merge reply on the way to ``tip`` was made from the branch that ends at ``node_id``."""
    opened = getattr(db, "_open", None)
    pair = opened(session_id) if callable(opened) else None
    return pair is not None and any(
        end.get("head_id") == node_id and end.get("session_id") == session_id
        for reply in pair[1].marked_in_chain(tip, "merged_from")
        for end in (reply.metadata or {}).get("merged_from") or ())


def _absorbed_by_merge_or_parent(
    db, session_id: str, node_id: str, single_tip: str,
) -> bool:
    """Whether ``node_id`` in ``merged_heads`` is a retired branch absorbed by
    a merge of several branches or by a parent follow-up chain continuing on top of an
    un-carried named spawn branch, rather than ``node_id``'s own branch
    running a follow-up turn to ``single_tip``."""
    if _merged_by_reply(db, session_id, node_id, single_tip):
        return True

    # If a tracked Job extended ``node_id`` (e.g. send_message Turn 2), ``single_tip``
    # is ``node_id``'s own live continuation and must snap ``node_id -> single_tip``.
    # One that has not started, like that of the message being placed, extended nothing yet.
    from openprogram.runtime.jobs.types import JobStatus
    for job in _fast_jobs(session_id):
        if getattr(job, "status", None) in (JobStatus.PENDING, JobStatus.QUEUED):
            continue
        if (
            getattr(job, "parent_msg_id", None) == node_id
            or getattr(job, "target_branch_head_id", None) == node_id
            or (getattr(job, "head_id", None) == single_tip and not getattr(job, "creates_agent", True))
        ):
            return False

    meta = _session_meta(db, session_id) or {}
    branches_map = meta.get("branches") or {}
    if node_id in branches_map and single_tip not in branches_map:
        # Check if the turn after ``node_id`` was an agent_delivery continuation
        # (which extends the helper itself) vs an absorbing parent follow-up.
        try:
            since = db.get_branch_since(session_id, node_id, single_tip) if hasattr(db, "get_branch_since") else None
            if since:
                first_after = since[0]
                text = str(first_after.get("content") or "")
                if (
                    first_after.get("message_origin") == "agent_delivery"
                    or text.startswith(("[message from ", "[task from ", "[From OpenProgram session "))
                ):
                    return False
        except Exception:
            _log.debug("failed checking parent chain absorption for %s", session_id, exc_info=True)
        return True
    return False


def _is_caller_mirrored_job(job, session_id: str) -> bool:
    """True when ``job`` in ``session_id/jobs.json`` is a caller-side mirror
    whose actual branch lives in another session."""
    if getattr(job, "parent_session_id", None) and job.parent_session_id != session_id:
        return True
    if (
        getattr(job, "relation", None) == "linked"
        and getattr(job, "caller_session_id", None) == session_id
        and getattr(job, "parent_session_id", None) == session_id
    ):
        return True
    return False


def _fast_jobs(session_id: str) -> list:
    """Read a session's jobs without taking interprocess file locks on cold scans,
    while still honouring tests that monkeypatch ``jobs.store.list_jobs``."""
    try:
        from openprogram.runtime.jobs import store as jobs_store
        if getattr(jobs_store.list_jobs, "__module__", "") != "openprogram.runtime.jobs.store":
            return list(jobs_store.list_jobs(session_id) or [])
        return list(jobs_store.stored_jobs(session_id).jobs)
    except Exception:
        return []


def _normalize_existing_target(
    session_id: str, node_id: str
) -> tuple[str, object]:
    """Snap an existing-branch target node onto its branch's CURRENT tip.

    ``to="SID:HEAD"`` names a BRANCH (via any node on it), not a fork
    point — the branch may have run more turns since the sender saw its
    head, so delivering onto the given node verbatim would fork a new
    branch off history instead of continuing the conversation. Forking
    off a node is the agent tool's job (``agent(start_from="SID:MSG_ID")``).

    Live branch containment runs before ``merged_heads`` when ``node_id``
    was extended along its own single live branch (e.g. a helper whose Turn 1
    tip ``H1`` was marked merged and then ran Turn 2 to ``H2``), so ``H1``
    snaps to ``H2`` instead of forking off stale ``H1`` or bypassing ``H2``'s
    archive flag. A retired branch head that is not an ancestor of a single
    unmerged extension (or was absorbed by a multi-parent merge / parent main
    branch) keeps its own identity.

    Returns one of:
      ("ok", tip_id)                      — deliver onto this tip
      ("ambiguous", [(name, tip_id), …])  — node is a shared ancestor of
                                            several branches
      ("none", None)                      — node is on no branch of the
                                            session (or doesn't exist)
    """
    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    tips = db.list_branches(session_id) or []
    # Fast path: the node already IS a branch tip.
    for t in tips:
        if t.get("head_msg_id") == node_id:
            return "ok", node_id

    containing: list[tuple[str, str]] = []
    for t in tips:
        tip = t.get("head_msg_id")
        if not tip:
            continue
        try:
            chain_ids = _branch_node_ids(db, session_id, str(tip))
        except Exception:
            continue
        if node_id in chain_ids:
            containing.append((t.get("name") or "", str(tip)))

    merged: set[str] = set()
    try:
        merged = set(db.merged_heads(session_id) or set())
    except Exception:
        _log.debug("merged heads unavailable session=%s", session_id, exc_info=True)

    if len(containing) == 1:
        single_tip = containing[0][1]
        if node_id in merged and _absorbed_by_merge_or_parent(db, session_id, node_id, single_tip):
            return "ok", node_id
        return "ok", single_tip
    if len(containing) > 1:
        return "ambiguous", containing
    if node_id in merged:
        return "ok", node_id
    return "none", None


def name_key(name: str) -> str:
    """A name with case, spaces and punctuation folded away, so a name is
    reached however it is spelled: with spaces as written, or with the
    underscores older agent names were stored with."""
    import re
    return "_".join(re.split(r"[\W_]+", (name or "").casefold())).strip("_")


def agent_tips(session_id: str) -> list[tuple[str, str]]:
    """The agents spawned in this session, as ``(label, tip)``: the name
    the ``agent`` call gave it and the current tip of its branch. A
    finished agent's branch is retired from the branch list and may be
    renamed by the auto-namer, yet the name it was spawned with stays
    its address — as in Claude Code, a finished agent can be messaged
    again by name. Newest first; archived agents and caller-mirrored
    cross-session rows are left out."""
    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    jobs = [
        j for j in _fast_jobs(session_id)
        if j.creates_agent and j.label and j.head_id and not _is_caller_mirrored_job(j, session_id)
    ]
    if not jobs:
        return []
    try:
        live = [str(b.get("head_msg_id")) for b in db.list_branches(session_id) or []
                if b.get("head_msg_id")]
    except Exception:
        live = []
    chains: dict[str, set[str]] = {}
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for job in sorted(jobs, key=lambda j: j.created_at or 0, reverse=True):
        tip = str(job.head_id)
        # The branch may have run more turns since the job ended (a
        # message delivered to it): its tip is the live branch that
        # contains the job's head.
        for t in live:
            if t not in chains:
                try:
                    chains[t] = _branch_node_ids(db, session_id, t)
                except Exception:
                    chains[t] = set()
            if job.head_id in chains[t]:
                tip = t
                break
        if tip in seen:
            continue
        try:
            if db.get_branch_meta(session_id, tip).get("archived"):
                continue
        except Exception:
            # Unknown archive state: keep the tip as a candidate.
            _log.debug("branch meta unavailable session=%s tip=%s", session_id, tip, exc_info=True)
        seen.add(tip)
        out.append((str(job.label), str(tip)))
    return out


def resolve_existing_target(
    to: str, current_session_id: str, *, allow_archived: bool = False,
) -> tuple[str, object]:
    """Resolve ``to`` (a ``SID:HEAD`` address or a branch name) onto an
    existing branch's CURRENT tip. Shared by ``send_message`` and the
    ``agent`` tool's ``to=`` dispatch — one addressing behavior, two
    callers.

    An archived branch resolves but is refused (one guard for every
    delivery path): archiving removes the branch's right to be
    disturbed, not its history. ``allow_archived=True`` skips that
    guard — ``archive_agent`` uses it to address archived branches.

    Returns ``("ok", (session_id, tip_id))`` or ``("error", body)``
    where ``body`` is the message without a tool prefix (each caller
    prepends its own ``[send_message error]`` / ``[agent error]`` tag).
    """
    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    _, tgt_sid, head = _parse_to(to)
    run_session = tgt_sid or current_session_id
    branch_from = head
    run_meta = _session_meta(db, run_session)
    # Fast O(1) path: exact session_id without `:HEAD` never triggers a
    # 200-session branch-name scan.
    if not branch_from and tgt_sid and run_meta is not None:
        return "error", (
            "to=\"SID:HEAD\" needs the branch head after the colon "
            "(see list_agents for ready targets)."
        )
    # Not valid SID:HEAD syntax (missing head, or the SID part is not
    # a session)? Treat the whole `to` as a branch NAME: exact match
    # first, unique prefix next (see _resolve_branch_by_name).
    if not branch_from or run_meta is None:
        status, resolved = _resolve_branch_by_name(to, allow_archived=allow_archived)
        if status == "ok":
            run_session, branch_from = resolved  # type: ignore[misc]
            run_meta = _session_meta(db, run_session)
        elif status == "ambiguous":
            lines = "\n".join(
                f"  «{n}» → {s}:{h}" for n, s, h in resolved  # type: ignore[union-attr]
            )
            return "error", (
                f"branch name {to!r} matches several branches — use the "
                f"exact SID:HEAD target:\n{lines}"
            )
        elif not branch_from and run_meta is not None:
            return "error", (
                "to=\"SID:HEAD\" needs the branch head after the colon "
                "(see list_agents for ready targets)."
            )
        else:
            return "error", (
                f"target {to!r} not found — it is neither a session:head "
                "target nor a branch name (see list_agents)."
            )

    if not allow_archived and run_session != current_session_id:
        if run_meta is not None and run_meta.get("archived"):
            return "error", (
                f"session {run_session} is archived — it no longer accepts "
                "messages or tasks. Its history is still readable with "
                "read_conversation."
            )
        if not addressable_conversation(run_meta):
            return "error", (
                f"conversation {run_session} cannot take messages: it is "
                "archived, a static import without a harness, a sub-agent's "
                "or a Try chat."
            )

    # SID:HEAD names a BRANCH, not a fork point: snap the given node
    # onto that branch's CURRENT tip so the delivery continues the
    # conversation instead of forking off a stale head.
    status, norm = _normalize_existing_target(run_session, branch_from)
    if status == "ok":
        if not allow_archived:
            try:
                archived = bool(
                    db.get_branch_meta(run_session, norm).get("archived")
                )
            except Exception:
                archived = False
            if archived:
                return "error", (
                    f"agent {run_session}:{norm} is archived — it no "
                    "longer accepts messages or tasks. Its history is "
                    "still readable with read_conversation, and "
                    f"agent(start_from=\"{run_session}:MSG_ID\") can fork it."
                )
        return "ok", (run_session, norm)
    if status == "ambiguous":
        lines = "\n".join(
            f"  «{n or '(unnamed)'}» → {run_session}:{h}" for n, h in norm  # type: ignore[union-attr]
        )
        return "error", (
            f"node {branch_from!r} is a shared ancestor of several "
            "branches — address the branch you mean by its current tip "
            f"(see list_agents):\n{lines}"
        )
    return "error", (
        f"target {to!r} not found — the node is on no branch of session "
        f"{run_session} (see list_agents for ready targets)."
    )


def _cold_named_branches(meta: dict, sid: str, *, allow_archived: bool = False) -> list[tuple[str, str, str]]:
    """Extract named branch candidates from the fields of a conversation, without its messages."""
    branches_meta = meta.get("branches") or {}
    merged = set() if allow_archived else set(meta.get("merged_heads") or [])
    out: list[tuple[str, str, str]] = []
    seen_heads: set[str] = set()
    for head, entry in branches_meta.items():
        if not head or head in merged or str(head).startswith("summary_"):
            continue
        if isinstance(entry, dict):
            if entry.get("archived") and not allow_archived:
                continue
            bname = str(entry.get("name") or "").strip()
        elif isinstance(entry, str):
            bname = entry.strip()
        else:
            continue
        if bname:
            out.append((bname, sid, str(head)))
            seen_heads.add(str(head))
    for ref in (meta.get("branch_refs") or {}).values():
        if not isinstance(ref, dict) or ref.get("status") == "aborted":
            continue
        head = ref.get("head_id")
        if not head or str(head) in seen_heads or head in merged or str(head).startswith("summary_"):
            continue
        lbl = ref.get("label")
        entry = lbl if isinstance(lbl, dict) else ({"name": lbl} if isinstance(lbl, str) else {})
        if entry.get("archived") and not allow_archived:
            continue
        bname = str(entry.get("name") or "").strip()
        if bname:
            out.append((bname, sid, str(head)))
            seen_heads.add(str(head))
    return out


def _shown(db, items: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """Those of these branches whose tip no rewind withdrew. Asked for the names that match, not for every conversation."""
    return _dedup_targets([item for item in items if item[2] not in db.withdrawn(item[1])])


def _dedup_targets(items: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str, str]] = []
    for label, sid, head in items:
        key = (sid, head)
        if key not in seen:
            seen.add(key)
            out.append((label, sid, head))
    return out


def _resolve_branch_by_name(name: str, *, allow_archived: bool = False) -> tuple[str, object]:
    """Resolve a branch NAME into a (session_id, head_id) target without
    reading the messages of 200 conversations.

    Exact match wins; a unique prefix is accepted next. The current
    session's branches are searched first, then addressable non-archived
    other sessions via lightweight ``get_session_meta`` and ``jobs.json``.
    Returns one of:
      ("ok", (session_id, head_id))
      ("ambiguous", [(name, session_id, head_id), ...])
      ("none", None)
    """
    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    needle = (name or "").strip()
    if not needle:
        return "none", None
    try:
        from openprogram.runtime.execution.run_control.binding import (
            _current_session_id,
        )
        cur = _current_session_id.get(None)
    except Exception:
        cur = None

    candidates: list[tuple[str, str, str]] = []
    extra_target_sids: list[str] = []
    if cur:
        try:
            cur_branches = list(db.list_branches(cur) or [])
            if allow_archived and hasattr(db, "list_archived_branches"):
                known_heads = {b.get("head_msg_id") for b in cur_branches}
                for ab in db.list_archived_branches(cur) or []:
                    if ab.get("head_msg_id") not in known_heads:
                        cur_branches.append(ab)
            for b in cur_branches:
                if b.get("archived") and not allow_archived:
                    continue
                bname = (b.get("name") or "").strip()
                head = b.get("head_msg_id")
                if bname and head:
                    candidates.append((bname, cur, str(head)))
        except Exception:
            _log.debug("current session branches unavailable for %s", cur, exc_info=True)
        for j in _fast_jobs(cur):
            if j.creates_agent and j.label and j.head_id and j.parent_session_id and j.parent_session_id != cur:
                if j.parent_session_id not in extra_target_sids:
                    extra_target_sids.append(str(j.parent_session_id))

    other_sids: list[str] = []
    seen_sids: set[str] = {cur} if cur else set()
    for extra_sid in extra_target_sids:
        if extra_sid and extra_sid not in seen_sids:
            seen_sids.add(extra_sid)
            other_sids.append(extra_sid)
    try:
        for row in db.list_sessions(limit=200, include_archived=allow_archived, with_record=True) or []:
            sid = row.get("id")
            if sid and sid not in seen_sids:
                seen_sids.add(str(sid))
                other_sids.append(str(sid))
    except Exception:
        _log.debug("session list unavailable for addressing", exc_info=True)

    # Cold sessions with spawned agent labels read from their Jobs, without their messages.
    cold_job_sessions: list[tuple[str, list[str]]] = []
    for sid in other_sids:
        meta = _session_meta(db, sid)
        if meta is None:
            continue
        if not allow_archived:
            if meta.get("archived") or not addressable_conversation(meta):
                continue
        elif meta.get("agent_trial"):
            continue
        candidates.extend(_cold_named_branches(meta, sid, allow_archived=allow_archived))
        s_jobs = [
            j for j in _fast_jobs(sid)
            if j.creates_agent and j.label and j.head_id and not _is_caller_mirrored_job(j, sid)
        ]
        if s_jobs:
            cold_job_sessions.append((sid, [str(j.label) for j in s_jobs]))

    cur_tips: list[tuple[str, str]] | None = None

    def _matching_agent_tips(predicate) -> list[tuple[str, str, str]]:
        nonlocal cur_tips
        matched: list[tuple[str, str, str]] = []
        if cur:
            if cur_tips is None:
                cur_tips = agent_tips(cur)
            for label, tip in cur_tips:
                if predicate(label):
                    matched.append((label, cur, tip))
        for sid, raw_labels in cold_job_sessions:
            if any(predicate(lbl) for lbl in raw_labels):
                # Only read the messages (agent_tips) for the specific session
                # whose spawned agent label actually matched ``needle``.
                for label, tip in agent_tips(sid):
                    if predicate(label):
                        matched.append((label, sid, tip))
        return _dedup_targets(matched)

    exact = _shown(db, [c for c in candidates if c[0] == needle])
    if not exact:
        exact = _matching_agent_tips(lambda lbl: lbl == needle)
    key = name_key(needle)
    if not exact and key:
        exact = _shown(db, [c for c in candidates if name_key(c[0]) == key])
        if not exact:
            exact = _matching_agent_tips(lambda lbl: name_key(lbl) == key)
    if len(exact) == 1:
        return "ok", (exact[0][1], exact[0][2])
    if len(exact) > 1:
        return "ambiguous", exact
    prefix = _shown(db, [c for c in candidates if c[0].startswith(needle)])
    if not prefix:
        prefix = _matching_agent_tips(lambda lbl: lbl.startswith(needle))
    if len(prefix) == 1:
        return "ok", (prefix[0][1], prefix[0][2])
    if len(prefix) > 1:
        return "ambiguous", prefix
    return "none", None


# --- conversations and saved Agents ------------------------------------
#
# A conversation by its id, ``SID:HEAD`` on its current line, or exact
# title; a saved Agent by name or id reaches its one conversation. This was
# the always-on hand-off's addressing; send_message took it over with the
# hand-off's job (design: agent-collaboration.html#tools).

_TITLE_SCAN = 500

HARNESS_SESSION_SOURCES = frozenset({
    "codex", "claude_code", "claude-code", "antigravity", "cursor",
    "gemini_cli", "gemini-cli", "deepseek_harness", "deepseek-harness",
    "hermes",
})


def addressable_conversation(session: dict | None) -> bool:
    """Whether ``session`` can be addressed directly by another conversation.

    Includes normal owner/channel conversations plus imported or harness-bound
    external agent sessions (Codex, Claude Code, Antigravity, Cursor, Gemini CLI,
    DeepSeek Harness, Hermes), while keeping archived/trial/sub-agent rows out.
    """
    from openprogram.runtime.conversation.always_on.runtime import owner_conversation
    if owner_conversation(session):
        return True
    if not session or session.get("archived") or session.get("agent_trial"):
        return False
    source = str(session.get("source") or "")
    if source in HARNESS_SESSION_SOURCES:
        return True
    if source in {"agent_spawn", "self_update_verify", "self_update_diagnose", "self_update_repair"}:
        return False
    if session.get("harness"):
        return True
    provider = session.get("provider_override")
    if provider:
        try:
            from openprogram.runtime.harness_link import is_harness_provider
            if is_harness_provider(str(provider)):
                return True
        except Exception:  # noqa: BLE001
            _log.debug("failed checking harness provider %s", provider, exc_info=True)
    return False


class AddressRefused(ValueError):
    """``to`` names no single conversation; the message says what does."""


def _title(session: dict) -> str:
    return str(session.get("title") or "").strip() or "Untitled conversation"


def _listed(rows: list[dict]) -> str:
    return ", ".join(f"“{_title(row)}” ({row['id']})" for row in rows[:10])


def _takes_messages(session: dict | None) -> dict:
    """``session`` when another agent may send it work: not archived,
    a static import without a harness, a sub-agent's or a Try chat."""
    if not addressable_conversation(session):
        raise AddressRefused("That conversation cannot take messages: it is archived, "
                             "a static import without a harness, a sub-agent's or a Try chat.")
    return session  # type: ignore[return-value]


def _at_head(session: dict, head: str, to: str) -> dict:
    """``SID:HEAD``: the conversation, when ``head`` is on its current line."""
    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    target = _takes_messages(session)
    if head not in _branch_node_ids(db, target["id"], target.get("head_id") or ""):
        if not any(row.get("id") == head for row in db.get_branch(target["id"]) or []):
            raise AddressRefused(f"{to!r} is not on the current line of “{_title(target)}”. Pass "
                                 "its id for that line, or a branch address from list_agents.")
    return target


def agents_named(to: str) -> list:
    """Saved Agents whose id or name is ``to`` (any case)."""
    from openprogram.runtime.agent_registry import manager
    wanted = to.casefold()
    return [spec for spec in manager.list_all()
            if wanted in (str(spec.id).casefold(), str(spec.name or "").strip().casefold())]


def _your_conversations(sender_id: str, rows: list[dict]) -> str:
    known = "; ".join([f"{_title(row)} ({row['id']})" for row in rows if row["id"] != sender_id][:20])
    return (f"Your conversations: {known or 'none'}. "
            "list_agents scope=\"all\" shows every Agent's conversations.")


def _conversation_of_agents(sender_id: str, agents: list, everyone: list[dict]) -> dict:
    """The one conversation, other than the sender, of the Agent ``to`` names."""
    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    # A list row can be older than the conversation's Try flag; check meta in O(1).
    rows = []
    for spec in agents:
        for row in db.list_sessions(limit=_TITLE_SCAN, agent_id=spec.id):
            if row["id"] == sender_id or not addressable_conversation(row):
                continue
            meta = row if row.get("old_form") else _session_meta(db, row["id"]) or row
            if addressable_conversation(meta):
                rows.append(meta)
    if len(rows) == 1:
        return rows[0]
    name = str(agents[0].name or agents[0].id)
    if rows:
        raise AddressRefused(f"Agent “{name}” has several conversations: {_listed(rows)}. "
                             "Pass the id of the one that should do this.")
    raise AddressRefused(f"Agent “{name}” has no other conversation to send this to, and only the "
                         f"user creates conversations. {_your_conversations(sender_id, everyone)}")


def resolve_conversation(sender_id: str, to: str) -> dict:
    """The conversation ``to`` names, in this order: its id, ``SID:HEAD``,
    its exact title (any case), then a saved Agent's id or name (any case).
    Raises :class:`AddressRefused` naming the choices."""
    from openprogram.runtime.context.session_database import default_db
    to = (to or "").strip()
    if not to:
        raise AddressRefused("Name who to send this to: a conversation's id or title, "
                             "an Agent's name or id, or SID:HEAD from list_agents scope=\"all\".")
    db = default_db()
    session = _session_meta(db, to)
    if session is not None:
        return _takes_messages(session)
    conversation_id, colon, head = to.partition(":")
    addressed = _session_meta(db, conversation_id) if colon and head else None
    if addressed is not None:
        return _at_head(addressed, head, to)
    rows = [row for row in db.list_sessions(limit=_TITLE_SCAN) if addressable_conversation(row)]
    matches = []
    for row in rows:
        if _title(row).casefold() == to.casefold():
            meta = _session_meta(db, row["id"]) or row
            if addressable_conversation(meta):
                matches.append(meta)
    if len(matches) == 1:
        return matches[0]
    if matches:
        listed = ", ".join(f"{row['id']}" for row in matches[:10])
        raise AddressRefused(f"Several conversations are titled {to!r} ({listed}); pass the id instead.")
    agents = agents_named(to)
    if agents:
        return _conversation_of_agents(sender_id, agents, rows)
    raise AddressRefused(f"No conversation is titled {to!r} and no Agent has that name or id. "
                         f"{_your_conversations(sender_id, rows)}")
