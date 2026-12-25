"""Server session lifecycle."""
from __future__ import annotations

import logging
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager

from openprogram.state.store.record.old_form import StillOld

from openprogram.runtime.execution import branch_holder
from openprogram.runtime.execution.branch_holder import Claim, Holder

from .. import server as state
from . import run_slots
from .run_slots import (
    ANNOUNCED_KINDS,
    branch_running_refusal,
    busy_refusal,
    locked_refusal,
    repeat_refusal,
)

_log = logging.getLogger(__name__)


def _cleanup_session_resources(session_id: str) -> None:
    """Let go of what this process holds for a deleted conversation: its entry with the runtime, its queues, its texts."""
    from openprogram.runtime.agent.loop.tool_cache import get_session_tool_cache
    from openprogram.runtime.context.compaction import fork
    from openprogram.runtime.conversation.run_control.priority import interrupt_wakes, note_user_waiting

    with state._sessions_lock:
        runtime = (state._sessions.pop(session_id, None) or {}).get("runtime")
    if hasattr(runtime, "close"):
        try:
            runtime.close()
        except Exception:
            _log.warning("the runtime of deleted session %s was not closed", session_id, exc_info=True)
    interrupt_wakes(session_id)
    note_user_waiting(session_id, False)
    fork.forget(session_id)
    get_session_tool_cache().invalidate_session(session_id)
    with state._follow_up_lock:
        state._follow_up_queues.pop(session_id, None)


#: Conversations being deleted, by the number of deletions under way;
#: guarded by ``_sessions_lock``.
_deleting: Counter[str] = Counter()


@contextmanager
def _deleting_sessions(*session_ids: str) -> Iterator[None]:
    """Refuse new work for conversations while they are deleted.

    A deletion stops their work first, and the clear that sends lets every
    client start the next queued message before the deletion is on disk."""
    with state._sessions_lock:
        _deleting.update(session_ids)
    try:
        yield
    finally:
        with state._sessions_lock:
            _deleting.subtract(session_ids)
            for session_id in session_ids:
                if _deleting[session_id] <= 0:
                    del _deleting[session_id]


def _session_deleted(session_id: str) -> bool:
    """Whether the conversation was deleted or is being deleted."""
    with state._sessions_lock:
        if session_id in _deleting:
            return True
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.files.placement import is_deleted

    root = getattr(default_db(), "root_path", None)
    return bool(root) and is_deleted(root, session_id)


def _remove_deleted_session_files(session_id: str) -> None:
    """Remove what a request refused because its conversation was deleted had
    stored in it meanwhile (attachments, pictures): the deletion is over and
    would leave them on disk."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.files.placement import is_deleted

    db = default_db()
    root = getattr(db, "root_path", None)
    try:
        if root and is_deleted(root, session_id) and db._session_dir(session_id).exists():  # noqa: SLF001
            db.delete_session(session_id)
    except Exception:
        # The request is refused all the same; only the files stay behind.
        _log.warning("files stored in deleted session %s not removed", session_id, exc_info=True)


def _stop_session_work(session_id: str, *, reason: str) -> list[str]:
    """Stop everything still working for a session that is going away.

    Cancels every unfinished root execution (its descendants follow the
    cancel) and every operation that is none, closes the session's open
    questions and approvals and drops the queued inbox entries. Each step is
    best-effort: a deleted session must still be deleted when one of them
    fails. Returns the execution ids a cancel was requested for.
    """
    from openprogram.state.store.record import old_form
    from openprogram.state.store.record.record import conversations_root

    if old_form.is_old(conversations_root(), session_id):
        return []       # nothing of this program ever ran in it, and to look would convert it
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.waits import DurableWaitStore
    from openprogram.runtime.execution.run_control.cancellation import (
        _cancel_canonical_execution,
    )
    from openprogram.state import disk_reserve

    disk_reserve.use()      # on a full disk the cancels are written with the space kept for deleting
    cancelled: list[str] = []
    try:
        store = default_store()
        executions = store.list_nonterminal(session_id=session_id)
    except Exception as exc:
        state._log(f"[stop_session_work] {session_id} list: {exc}")
        store, executions = None, []
    for execution in executions:
        if execution.parent_execution_id:
            continue
        try:
            _cancel_canonical_execution(execution, reason_code="cancel.session")
            cancelled.append(execution.execution_id)
        except Exception as exc:
            state._log(f"[stop_session_work] cancel {execution.execution_id}: {exc}")
        state._tell_stopped({"session_id": session_id, "execution_id": execution.execution_id})
    for claim in branch_holder.claims(session_id):
        claim.stop.set()
    if store is not None:
        # A cancel closes its own execution's waits; a wait whose execution
        # could not be cancelled must still stop prompting the user.
        try:
            waits = DurableWaitStore(store)
            for execution_id in {w.execution_id for w in waits.list_open(session_id=session_id)}:
                waits.cancel_execution(execution_id)
        except Exception as exc:
            state._log(f"[stop_session_work] waits {session_id}: {exc}")
    try:
        from openprogram.runtime.conversation.peer_agents import inbox
        inbox.clear(session_id, reason=reason)
    except Exception as exc:
        state._log(f"[stop_session_work] inbox {session_id}: {exc}")
    return cancelled


#: Fields ``_save_session`` keeps that a reopened conversation shows again.
_SAVED_USAGE_KEYS = ("_chat_usage", "_last_context_stats", "_last_exec_session", "_last_exec_cumulative_usage")


def _saved_usage(row) -> dict:
    """What a session row keeps of the conversation's usage.

    ``_context_rev`` counts graph changes in the process that saved it. Kept,
    it never equals this process's count, and the saved reading is refused.
    """
    if not isinstance(row, dict):
        return {}
    saved = {key: row[key] for key in _SAVED_USAGE_KEYS if row.get(key) is not None}
    stats = saved.get("_last_context_stats")
    if isinstance(stats, dict):
        saved["_last_context_stats"] = {key: value for key, value in stats.items() if key != "_context_rev"}
    return saved


def _get_or_create_session(session_id: str = None,
                                agent_id: str = None,
                                *,
                                channel: str = None,
                                account_id: str = None,
                                peer: str = None,
                                hydrate_messages: bool = True) -> dict:
    """Get or create a conversation with its own DAG session + Runtime.

    If ``agent_id`` is provided the new conversation is bound to that
    agent; otherwise it lands in the registry's default agent. Existing
    conversations keep whatever agent they were created under — we
    never rebind on lookup.

    The optional ``channel`` / ``account_id`` / ``peer`` triple binds the
    new conversation to a chat channel (e.g. ``wechat`` + ``baby``).
    Ignored on lookup of existing conversations — call
    ``set_conversation_channel`` to change them after creation.
    """
    if session_id is None:
        session_id = "local_" + uuid.uuid4().hex[:10]
    with state._sessions_lock:
        known = session_id in state._sessions
    if not known:
        # Read outside the lock: a first read of a long conversation must
        # not hold every other conversation's lookup. Protocol-3 bounded loads
        # pass ``hydrate_messages=False`` so the first screen does not walk the
        # entire branch before sending the newest page of turns.
        try:
            from openprogram.runtime.context.session_database import default_db
            _db = default_db()
            _sess = _db.get_session(session_id)
            _hydrated = (_db.get_branch_outline(session_id) or []) if _sess and hydrate_messages else []
            _hydrated_head = _sess.get("head_id") if _sess else None
        except StillOld:
            raise       # it is there, so nobody begins an empty one in its place
        except Exception:
            _hydrated = []
            _sess = None
            _hydrated_head = None
    with state._sessions_lock:
        if session_id not in state._sessions:
            resolved_agent = agent_id or state._default_agent_id()
            if known:
                # Removed while unlocked: read it again.
                from openprogram.runtime.context.session_database import default_db
                _hydrated = (default_db().get_branch_outline(session_id) or []) if hydrate_messages else []
                _sess = default_db().get_session(session_id)
                _hydrated_head = _sess.get("head_id") if _sess else None
            resolved_agent = (
                agent_id
                or ((_sess or {}).get("agent_id") if isinstance(_sess, dict) else None)
                or resolved_agent
            )
            # A new conversation follows its Agent's model (read at each
            # turn, never copied onto it); only a model the person picked
            # in the draft is stored as the branch's own. Existing rows keep
            # their stored pick.
            _is_new = not isinstance(_sess, dict) or not _sess
            _inherit_prov = None
            _inherit_model = None
            if _is_new and state._user_pinned_provider and state._user_pinned_model:
                _inherit_prov = state._user_pinned_provider
                _inherit_model = state._user_pinned_model
                state._user_pinned_provider = None
                state._user_pinned_model = None
            state._log(
                f"[_get_or_create_session] creating {session_id!r} "
                f"inherit_prov={_inherit_prov!r} inherit_model={_inherit_model!r}"
            )
            state._sessions[session_id] = {
                "id": session_id,
                "runtime": None,          # created lazily on first message
                "agent_id": resolved_agent,  # so _resolve's agent-default tier fires
                "provider_name": ((_sess or {}).get("provider_name") if isinstance(_sess, dict) else None)
                                 or _inherit_prov,
                # Read the persisted per-conv override back (same pattern as
                # provider_name above); fall back to the global pinned value.
                # Without this a rebuilt session loses the user's model pick and
                # dispatch falls back to the agent/global default.
                "provider_override": ((_sess or {}).get("provider_override") if isinstance(_sess, dict) else None)
                                     or _inherit_prov,
                "model_override": ((_sess or {}).get("model_override") if isinstance(_sess, dict) else None)
                                  or _inherit_model,
                "messages": _hydrated,
                "_messages_hydrated": hydrate_messages,
                "head_id": _hydrated_head,
                "tools_override": ((_sess or {}).get("tools_override") if isinstance(_sess, dict) else None),
                "thinking_effort": ((_sess or {}).get("thinking_effort") if isinstance(_sess, dict) else None),
                "permission_mode": ((_sess or {}).get("permission_mode") if isinstance(_sess, dict) else None),
                # What the last save kept of the conversation's usage
                # (``_save_session``), shown until the next turn measures it.
                **_saved_usage(_sess),
            }
            # session.start on the bus — plugin subscribers included.
            # emit_safe swallows failures: never break session creation.
            from openprogram.runtime.events import emit_safe
            emit_safe("session.start", "system", {
                "session_id": session_id,
                "agent_id": resolved_agent,
                "channel": channel,
            }, {"session": session_id})
            if _is_new and _inherit_prov and _inherit_model:
                try:
                    from openprogram.runtime.conversation.session_settings.session_model import write_session_chat_model
                    write_session_chat_model(
                        session_id, _inherit_prov, _inherit_model, agent_id=resolved_agent)
                except Exception:
                    # The session opens on the default model instead of the
                    # inherited one.
                    _log.warning(
                        "inherited chat model not written for session %s", session_id, exc_info=True)
        return state._sessions[session_id]


def _selected_branch(session_id: str) -> str | None:
    """The branch selected now (``active_branch_id``), or ``None`` unread."""
    try:
        from openprogram.runtime.context.session_database import default_db
        return (default_db().get_session(session_id) or {}).get("active_branch_id")
    except Exception:
        _log.debug("selected branch not read for %s", session_id, exc_info=True)
        return None


def _selected_head(session_id: str) -> str | None:
    """The conversation's head: the last message of the selected branch."""
    from openprogram.runtime.context.session_database import default_db
    return (default_db().get_session(session_id) or {}).get("head_id")


def _places(session_id: str) -> list[Holder]:
    """Who has each branch of the conversation, one per branch."""
    from openprogram.runtime.execution import default_store

    first: dict[str, Holder] = {}
    for place in branch_holder.holders(default_store(), session_id):
        first.setdefault(place.branch_id, place)
    return list(first.values())


def _task_on(session_id: str, branch_id: str | None = None) -> dict | None:
    """What clients are told of who has a branch (``None``: the selected one)."""
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.projections.foreground import foreground_task

    store = default_store()
    place = branch_holder.holder(store, session_id, branch_id)
    return foreground_task(store, place) if place is not None else None


def _is_run_active(session_id: str) -> bool:
    """Is any turn of this conversation running, on any branch?

    The guard of every operation that moves the head or rewrites history
    (retry, edit, rewind, merge, delete): none of them may run
    while a turn writes to the conversation, whichever branch it is on.
    """
    return bool(_places(session_id))


def running_session_ids() -> set[str]:
    """The conversations in which somebody has a branch."""
    from openprogram.runtime.execution import default_store

    return {place.session_id for place in branch_holder.holders(default_store())}


def _run_identity(session_id: str) -> dict | None:
    """The turn that makes a session active, as the ids its clear will name.

    A client that learns ``run_active`` from a load holds a running slot until
    a ``running_task_clear`` matches it; an anonymous slot matches nothing, so
    the load hands over the identity together with the flag. The execution's
    ``status_version`` rides along when the turn has one: a Stop is an exact
    command, so a client that reconnected mid-turn needs the version to cancel
    the turn it sees rather than only pretending to.

    Every reader that tells a client about the run (a load, ``get_run_state``,
    ``running_branches``) goes through here. The release of a claim always
    sends the clear that names it, so one handed out here is closed too.
    """
    task = _task_on(session_id)
    return operation_identity(task) if task is not None else None


def operation_identity(task: dict) -> dict:
    """The ids a client names a running operation by: its turn ids, its
    ``op_id`` and ``op_kind``, and the version an exact Stop needs."""
    identity = {
        "msg_id": task.get("msg_id") or "",
        "execution_id": task.get("execution_id") or "",
        "op_kind": task.get("op_kind") or "reply",
    }
    if task.get("op_id"):
        identity["op_id"] = task["op_id"]
    version = task.get("status_version")
    if identity["execution_id"] and isinstance(version, int) and not isinstance(version, bool):
        identity["status_version"] = version
    elif not identity["execution_id"] and isinstance(task.get("op_version"), int):
        # An operation with no execution is stopped by its op_id at this version.
        identity["status_version"] = task["op_version"]
    if task.get("worker_id"):
        identity["worker_id"] = task["worker_id"]
    return identity


#: How long a repeat of a keyed rewind, revert or reapply waits for the
#: request that has the branch with its key: the store's own budget for a
#: conversation lock.
REPEAT_JOIN_SECONDS = 60.0


def repeated_request_refusal(session_id: str, key: str | None, *,
                             fingerprint: str | None = None) -> dict | None:
    """Distinguish a send being prepared from a committed replay or an ID collision."""
    if not key:
        return None
    claim = next((claim for claim in branch_holder.claims(session_id) if claim.key == key), None)
    if not key.startswith("send:"):
        return repeat_refusal(claim) if claim is not None else None
    from openprogram.interfaces.server.websocket_actions.chat.turn_repeat import admitted_send, pending_send

    receipt = admitted_send(session_id, key.removeprefix("send:"), fingerprint)
    if not receipt and claim is None:
        return None
    return {"kind": claim.kind if claim is not None else "reply", **(receipt or pending_send())}


def reserve_operation(session_id: str, kind: str, owner: str, *,
                      branch_id: str | None = None, scope: str = "branch",
                      key: str | None = None, on_repeat: str = "join",
                      fingerprint: str | None = None, label: str = "_chat") -> tuple[dict | None, Claim | None]:
    """Take one branch for a foreground operation: ``(None, claim)``, else
    ``(refusal, None)`` (``code``, ``kind`` of what is running, ``error``).

    ``kind`` is what the operation is (``reply``, ``compact``, ``rewind``,
    ``retry``, ``edit``, ``branch``, ``function``); ``owner`` names it the way
    a turn's message id does. ``branch_id`` ``None`` is the selected branch.
    Branches never block each other: only the operation's own branch has to be
    free. ``scope="conversation"`` (a rewind that changes files) is refused
    while any other branch runs or waits on an approval, naming that branch,
    and while it runs no branch is given out.

    ``key`` is the request's own key. A request whose key is on the claim in
    the way repeats that operation: with ``on_repeat="join"`` (a rewind,
    revert or reapply, whose store returns the first outcome for a key) it
    waits for that operation to end, up to ``REPEAT_JOIN_SECONDS``, and then
    takes the branch; with ``on_repeat="refuse"`` (a send or a function run)
    it is answered according to its durable receipt.

    Call it off the event loop: it waits for the conversation's lock.
    """
    from openprogram.interfaces.server.websocket_actions.chat.turn_repeat import admitted_send
    from openprogram.state.store.session.files.session_lock import SessionLockTimeout

    try:
        claim = branch_holder.take(session_id, branch_id, owner=owner, kind=kind, scope=scope, key=key, label=label,
                                   repeat_wait=REPEAT_JOIN_SECONDS if on_repeat == "join" else 0.0)
    except SessionLockTimeout as exc:
        return locked_refusal(exc.waited, exc.holder), None
    except TimeoutError:
        return busy_refusal("reply", other_branch=True), None
    except branch_holder.BranchTaken as taken:
        repeated = (repeated_request_refusal(session_id, key, fingerprint=fingerprint)
                    if on_repeat == "refuse" else None)
        return repeated or _taken_refusal(taken.holder, branch_id), None
    refusal = None
    if on_repeat == "refuse" and key:
        # Its first attempt may have been admitted while this one waited.
        receipt = admitted_send(session_id, key.removeprefix("send:"), fingerprint)
        refusal = {"kind": kind, **receipt} if receipt else None
    if scope == "conversation":
        blockers = _operation_blockers(session_id, branch_id, claim)
        refusal = branch_running_refusal(blockers) if blockers else None
    if refusal is not None:
        claim.release()
        return refusal, None
    if kind in ANNOUNCED_KINDS:
        # Every client shows it as this branch's run, with its kind and Stop.
        claim.tell()
    return None, claim


def _taken_refusal(place: Holder | None, branch_id: str | None) -> dict:
    """The refusal naming who has the branch."""
    claim = place.claim if place is not None else None
    return busy_refusal(claim.kind if claim is not None else "reply", branch_id=branch_id,
                        op_id=claim.op_id if claim is not None else None,
                        other_branch=claim is not None and claim.scope == "conversation")


def reserve_branch_operation(session_id: str, owner: str, *, target_head: str | None = None,
                             subtree: bool = False) -> tuple[dict | None, Claim | None]:
    """Take the selected branch for a branch delete: ``(None, claim)``, else
    ``(refusal, None)``.

    Branches never block each other, so a turn on another branch does not
    refuse it, unless the delete lands on that branch: ``target_head`` is
    its tip, or the removed subtree (``subtree=True``) holds its tip. The
    refusal names that branch. Switching the selected branch is not a branch
    operation (``switch_branch``).
    """
    refusal, claim = reserve_operation(session_id, "branch", owner)
    if refusal is not None:
        return refusal, None
    blocker = _running_branch_at(session_id, target_head=target_head, subtree=subtree)
    if blocker is None:
        return None, claim
    claim.release()
    refusal = busy_refusal(blocker.get("op_kind") or "reply", branch_id=blocker.get("branch_id"),
                           op_id=blocker.get("op_id"), other_branch=True)
    name = blocker.get("branch_name")
    label = f"Branch “{name}”" if name else "Another branch"
    refusal["error"] = f"{label} is running there; stop it first or wait for it to end."
    refusal["blocking"] = blocker
    return refusal, None


def branches_through(session_id: str, node_ids) -> list[str]:
    """The recorded branches whose line holds any of ``node_ids``.

    A node on a common ancestor belongs to every branch that leaves from
    below it; a node only one branch reached belongs to that one."""
    wanted = {node for node in node_ids or () if node}
    if not wanted:
        return []
    try:
        from openprogram.runtime.context.session_database import default_db
        db = default_db()
        row = db.get_session(session_id) or {}
    except Exception:
        _log.debug("branch records not read for %s", session_id, exc_info=True)
        return []
    heads = {key: ref.get("head_id") for key, ref in (row.get("branch_refs") or {}).items()
             if isinstance(ref, dict) and ref.get("status") != "aborted" and ref.get("head_id")}
    active = row.get("active_branch_id")
    if active and row.get("head_id"):
        heads[active] = row.get("head_id")
    found = []
    for key, head in heads.items():
        if head in wanted:
            found.append(key)
            continue
        try:
            chain = db.get_branch(session_id, head) or []
        except Exception:
            chain = []
        if any(message.get("id") in wanted for message in chain):
            found.append(key)
    return sorted(found)


def running_branch_among(session_id: str, branch_ids) -> dict | None:
    """The first of ``branch_ids`` with a turn or an operation on it, as
    the identity a Stop needs and its name; ``None`` when all are free."""
    wanted = {b for b in branch_ids or () if b}
    running = sorted((branch for branch in _running_branches(session_id) if branch["branch_id"] in wanted),
                     key=lambda branch: branch["branch_id"])
    if not running:
        return None
    names, _ = _branch_names(session_id)
    blocker = running[0]
    return {**blocker, **({"branch_name": names[blocker["branch_id"]]} if blocker["branch_id"] in names else {})}


def _branches_refusal(blocker: dict) -> dict:
    """The refusal naming the branch an operation would land on, with what
    a "Stop it" button needs (``blocking``)."""
    refusal = busy_refusal(blocker.get("op_kind") or "reply", branch_id=blocker.get("branch_id"),
                           op_id=blocker.get("op_id"), other_branch=not blocker.get("selected"))
    name = blocker.get("branch_name")
    label = ("This branch" if blocker.get("selected")
             else f"Branch “{name}”" if name else "Another branch")
    refusal["error"] = f"{label} is running; stop it first or wait for it to end."
    refusal["blocking"] = blocker
    return refusal


def reserve_branches_operation(session_id: str, branch_ids, kind: str,
                               owner: str, *, key: str | None = None) -> tuple[dict | None, list[Claim]]:
    """Take every branch an operation touches: ``(None, claims)`` when all
    are had, else ``(refusal, [])`` naming the busy branch.

    Only the branches the operation touches have to be free (a delete on a
    common ancestor touches every branch below it; an Agent switch only its
    own; a merge its source and target): a turn on any other branch keeps
    running. Branches are taken in sorted order, so two operations that
    overlap cannot hold one each and wait for the other.
    ``release_branches_operation`` gives them back. ``key`` joins a repeat of
    the keyed operation that has a branch (``reserve_operation``)."""
    selected = _selected_branch(session_id)
    targets = sorted({b for b in branch_ids or () if b}) or [selected or ""]
    held: list[Claim] = []
    for branch_id in targets:
        refusal, claim = reserve_operation(session_id, kind, f"{owner}@{branch_id or 'selected'}", key=key,
                                           branch_id=None if not branch_id or branch_id == selected else branch_id)
        if refusal is not None:
            release_branches_operation(held)
            if refusal.get("code") == "conversation_locked":
                return refusal, []
            blocker = running_branch_among(session_id, [branch_id]) or {
                "branch_id": branch_id or selected, "selected": not branch_id or branch_id == selected}
            return {**refusal, **_branches_refusal(blocker)}, []
        held.append(claim)
    return None, held


def release_branches_operation(held) -> None:
    for claim in held or ():
        claim.release()


def _running_branch_at(session_id: str, *, target_head: str | None,
                       subtree: bool) -> dict | None:
    """The running turn on another branch that an operation at
    ``target_head`` would land on, if any."""
    if not target_head:
        return None
    running = [branch for branch in _running_branches(session_id) if not branch["selected"]]
    if not running:
        return None
    try:
        from openprogram.runtime.context.session_database import default_db
        db = default_db()
        row = db.get_session(session_id) or {}
    except Exception:
        _log.debug("branch records not read for %s", session_id, exc_info=True)
        db, row = None, {}
    refs = row.get("branch_refs") or {}
    names, _selected = _branch_names(session_id)
    for identity in running:
        branch_id = identity["branch_id"]
        head = (refs.get(branch_id) or {}).get("head_id") if branch_id else None
        hit = False
        if head:
            if head == target_head:
                hit = True
            elif subtree and db is not None:
                try:
                    chain = db.get_branch(session_id, head) or []
                except Exception:
                    chain = []
                hit = any(message.get("id") == target_head for message in chain)
        if hit:
            if branch_id in names:
                identity["branch_name"] = names[branch_id]
            return identity
    return None


def _operation_blockers(session_id: str, branch_id: str | None, own: Claim) -> list[dict]:
    """What runs or waits on the branches that ``own`` did not take, each with
    the ids a Stop needs and its branch's name."""
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.projections.foreground import open_root_turns

    blockers: dict[str, dict] = {}
    for running in _running_branches(session_id):
        if running["branch_id"] == own.branch_id:
            continue
        key = running["execution_id"] or running.get("op_id") or running["msg_id"]
        blockers[key] = {name: value for name, value in running.items() if name != "selected"}
    try:
        open_turns = open_root_turns(default_store(), session_id)
    except Exception:
        _log.debug("open turns not read for %s", session_id, exc_info=True)
        open_turns = []
    for turn in open_turns:
        if branch_id is not None and turn.get("branch_id") == branch_id:
            continue
        blockers.setdefault(turn["execution_id"], {**_branch_identity(turn)})
    names, selected = _branch_names(session_id)
    out = []
    for blocker in blockers.values():
        if blocker.get("branch_id") in names:
            blocker["branch_name"] = names[blocker["branch_id"]]
        if branch_id is None and blocker.get("branch_id") in (None, selected):
            blocker["selected"] = True
        out.append(blocker)
    return out


def _branch_names(session_id: str) -> tuple[dict[str, str], str | None]:
    """Each recorded branch's name, and the selected branch's id."""
    try:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store.session.branch_config import branch_record
        row = default_db().get_session(session_id) or {}
    except Exception:
        return {}, None
    names = {}
    for key in row.get("branch_refs") or {}:
        name = branch_record(row, key).get("name")
        if isinstance(name, str) and name:
            names[key] = name
    return names, row.get("active_branch_id")


def cancel_operation(session_id: str, op_id: str) -> dict:
    """Stop the operation ``op_id`` of a conversation, on whichever branch.

    An operation with no execution (/compact, a rewind) sees its stop
    through the event of its claim and ends; one that became a turn is stopped
    the way every turn is. Returns ``{"ok", "op_kind", "op_version"}`` or
    ``{"ok": False, "code": "not_found"}`` for an operation that ended.
    """
    found = next((claim for claim in branch_holder.claims(session_id) if claim.op_id == op_id), None)
    if found is None:
        return {"ok": False, "code": "not_found", "op_id": op_id,
                "error": "That operation has already ended."}
    found.version += 1
    found.stop.set()
    result = {"ok": True, "op_id": op_id, "op_kind": found.kind, "op_version": found.version}
    if found.execution_id:
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.run_control.cancellation import _cancel_canonical_execution
        execution = default_store().get_execution(found.execution_id)
        if execution is not None:
            try:
                _cancel_canonical_execution(execution, reason_code="cancel.user")
            except Exception as exc:  # noqa: BLE001 - an ended turn has nothing to stop
                result["note"] = f"{type(exc).__name__}: {exc}"
    return result


def _tell_stopped(execution: dict) -> None:
    """A stop of a turn was accepted: tell the clients at once that it ends.

    The turn has its branch until its thread is done; a message sent now
    waits for that. A stop on the selected branch supersedes the automatic
    turns that wait for it."""
    session_id, execution_id = execution.get("session_id"), execution.get("execution_id")
    claim = next((claim for claim in branch_holder.claims(session_id) if claim.execution_id == execution_id),
                 None) if session_id and execution_id else None
    if claim is None:
        return
    if claim.branch_id in ("", _selected_branch(session_id)):
        from openprogram.runtime.conversation.run_control.priority import interrupt_wakes
        interrupt_wakes(session_id)
    claim.tell()


def _branch_identity(task: dict) -> dict:
    identity = {"branch_id": task.get("branch_id"), **operation_identity(task)}
    if task.get("reason_code"):
        identity["reason_code"] = task.get("reason_code")
    if task.get("status"):
        identity["status"] = task.get("status")
    return identity


def _running_branches(session_id: str) -> list[dict]:
    """Everyone who has a branch of the conversation, each naming the branch.

    The selected branch's turn first (the one ``run_active`` reports), then
    the turns on other branches.
    """
    from openprogram.interfaces.server.branch_settings import current_branch
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.projections.foreground import foreground_task

    store, selected = default_store(), _selected_branch(session_id) or ""
    branches: list[dict] = []
    for place in _places(session_id):
        task = foreground_task(store, place)
        if place.branch_id == selected:
            branches.insert(0, {**operation_identity(task), "branch_id": current_branch(session_id), "selected": True})
        else:
            branches.append({**_branch_identity({**task, "branch_id": place.branch_id}), "selected": False})
    return branches


def side_branch_target(session_id: str | None, body: dict) -> str | None:
    """The recorded, unselected branch a message names with ``branch_id``.

    ``None`` for a message to the selected branch (no ``branch_id``, or the
    selected one). Raises ``BranchConfigConflict('branch_gone')`` for a
    branch with no live record.
    """
    branch_id = body.get("branch_id") if isinstance(body, dict) else None
    if not session_id or not isinstance(branch_id, str) or not branch_id:
        return None
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.branch_config import BranchConfigConflict
    row = default_db().get_session(session_id) or {}
    if branch_id == row.get("active_branch_id"):
        return None
    ref = (row.get("branch_refs") or {}).get(branch_id)
    if not isinstance(ref, dict) or ref.get("status") == "aborted" or not ref.get("head_id"):
        raise BranchConfigConflict("The branch no longer exists; reload the conversation.",
                                   code="branch_gone")
    return branch_id


# -- Switching the selected branch ------------------------------------------
#
# Which branch is selected is what the person looks at, not where anything
# runs. A switch takes no branch and is never refused because a turn or an
# operation runs on the branch left or the branch entered: each keeps its own.


def switch_branch(session_id: str, head_id: str, *, branch_id: str | None = None,
                  meta_update: dict | None = None) -> dict:
    """Select the branch ending at ``head_id`` (``branch_id`` names its record).

    Moves HEAD with its compare-and-set and tells every client which run is
    now the selected one. Returns ``{"ok", "previous_head_id",
    "active_branch_id"}``, with ``code``/``error`` when HEAD moved under it.
    """
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.branch_config import branch_identity
    db = default_db()
    before = db.get_session(session_id) or {}
    previous_head = before.get("head_id")
    left = before.get("active_branch_id") or branch_identity(session_id, previous_head)
    if not state._set_active_head(session_id, head_id, expected_head_id=previous_head,
                                  branch_id=branch_id, meta_update=meta_update):
        return {"ok": False, "code": "head_changed", "previous_head_id": previous_head,
                "error": "conversation head changed during checkout"}
    entered = _selected_branch(session_id)
    now_shown = _task_on(session_id)
    if left and left != entered:
        going_on = _task_on(session_id, left)
        if going_on is not None:
            # The branch left keeps running: a client holding it as the
            # selected run lets it go, and sees it as that branch's run.
            state._emit_running_task_event(session_id, cleared_msg_id=going_on.get("msg_id"),
                                           cleared_execution_id=going_on.get("execution_id"))
            state._emit_branch_running_task_event(session_id, left)
        if now_shown is not None:
            state._emit_branch_running_task_event(session_id, entered, cleared_msg_id=now_shown.get("msg_id"),
                                                  cleared_execution_id=now_shown.get("execution_id"))
    if now_shown is not None:
        state._emit_running_task_event(session_id)
    return {"ok": True, "previous_head_id": previous_head, "active_branch_id": entered}


class _ServerClaims:
    """This server as the host of the claims of its process: it shares them
    with the other workers and tells every client who has a branch."""

    moved = staticmethod(run_slots.move_claim)
    dropped = staticmethod(run_slots.drop_claim)
    elsewhere = staticmethod(run_slots.claims_elsewhere)

    @staticmethod
    def acquire(claim: Claim) -> bool:
        return not _session_deleted(claim.session_id) and run_slots.acquire_claim(claim)

    @staticmethod
    def told(claim: Claim, *, released: bool) -> None:
        ids = {"cleared_msg_id": claim.owner, "cleared_execution_id": claim.execution_id} if released else {}
        if claim.branch_id and claim.branch_id != _selected_branch(claim.session_id):
            state._emit_branch_running_task_event(claim.session_id, claim.branch_id, **ids)
        else:
            state._emit_running_task_event(claim.session_id, **ids)


branch_holder.register_host(_ServerClaims())


def _watch_worker_loop() -> None:
    """Have the conversation lock log a wait taken on the Worker's loop."""
    from openprogram.state.store.session.files import session_lock
    session_lock.watch_event_loop(lambda: getattr(state, "_loop", None))


_watch_worker_loop()
