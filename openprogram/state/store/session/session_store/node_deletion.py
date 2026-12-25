"""SessionStore node deletion: remove single DAG nodes, splice, undo.

Deleting a node removes it and splices whatever followed it onto its
predecessor, the way deleting a box in a diagram leaves its neighbours
in place. The pieces a node owns go with it: everything hung off it by
``caller`` (a reply's tool calls, a call's sub-calls, the agent branch a
call spawned). What merely came after it in the conversation stays and
moves up.

The nodes stay in the record, marked as deleted: no reader sees them and what
followed them follows the node before. The operation (space ``op``, one key for
each) names them with every edge, HEAD, branch name and branch record that changed, so
``restore_deleted_nodes`` puts the graph back exactly for ``UNDO_FOR``. After
that the bulk process purges them, and the operation says ``purged``.
"""
from __future__ import annotations

from collections.abc import Iterable

from openprogram.state.store.record import COPIED, Write, copies_of

from ..record_nodes import DELETION
from . import shared

UNDO_FOR = 24 * 3600


def deletion_key(op_id: str) -> str:
    return f"{DELETION}:{op_id}"


def numbers_of(session_log: shared.Any, ids: Iterable[str] | None) -> list[int] | None:
    """The numbers of the messages a name or a title was made from; ``None`` when one of them was deleted since."""
    nodes = [session_log.nodes_by_id.get(id) for id in ids or ()]
    return None if None in nodes else [node.seq for node in nodes]


def note_deletion(w: Write, ids: Iterable[str], op_id: str | None = None, **facts: shared.Any) -> dict:
    """Name what a write deletes, so that it is purged a day later; ``facts`` undo it until then."""
    op_id = op_id or shared.uuid.uuid4().hex[:12]
    facts = {"created_at": shared.time.time(), "deleted": list(ids), **facts}
    w.operation(deletion_key(op_id), DELETION, nodes=[n for id in facts["deleted"] if (n := w.find(id)) is not None], **facts)
    return {"op_id": op_id, **facts}


class NodeDeletionError(ValueError):
    """The request names a node that cannot be deleted."""


class NodeDeletionOperations:
    def note_copy(self, session_id: str, msg_id: str, copy_id: str, ids: dict[str, str] | None = None) -> None:
        """Let two conversations know of each other, so that a deletion in one names the other.

        ``copy_id`` begins with the messages of ``session_id`` up to
        ``msg_id``. The first is told before anything is copied; with ``ids``,
        the id of each message there → its own, the copy is.
        """
        with self._opened_for_write(session_id if ids is None else copy_id) as pair:
            if pair is None:
                return
            with pair[0].writing() as w:
                if ids is None:
                    w.put("fork", copy_id, {"node": w.find(msg_id), "created": w.stamp})
                else:
                    w.put("field", "forked_from", {"conversation": session_id, "node": msg_id})
                    w.put(COPIED, "ids", ids)
                pair[0].forget()

    def delete_nodes(self, session_id: str, node_ids: list[str], *, idempotency_key: str | None = None) -> dict:
        """Delete ``node_ids``, splice their successors, return what changed.

        The same request again, by its ``idempotency_key``, changes nothing
        and returns what the first one did. ``copies`` names the other
        conversations that still hold one of the messages: a fork has its own.

        Raises ``NodeDeletionError`` when a node is missing or is
        structure rather than content: the ROOT, a spawn-branch root (its
        caller call owns it), a compaction summary, or merge/attach
        machinery.
        """
        targets = [n for n in dict.fromkeys(node_ids or []) if n]
        if not targets:
            raise NodeDeletionError("no nodes to delete")
        with self._opened_for_write(session_id) as pair:
            if pair is None:
                raise NodeDeletionError(f"unknown session {session_id!r}")
            session_log, idx = pair
            known = session_log.items("op").get(deletion_key(idempotency_key)) if idempotency_key else None
            if known is None:
                done = self._delete_locked(session_id, session_log, idx, targets, idempotency_key)
            else:
                done = {"op_id": idempotency_key, "session_id": session_id, "deleted": [], **known["facts"], "replayed": True}
        return {**done, "copies": copies_of(session_log.record, done["deleted"])}

    def _delete_locked(self, session_id, session_log, idx, targets, op_id) -> dict:
        nodes = idx.nodes_by_id
        for nid in targets:
            node = nodes.get(nid)
            if node is None:
                raise NodeDeletionError(f"unknown node {nid!r}")
            md = node.metadata or {}
            if md.get("display") == "root":
                raise NodeDeletionError("the root cannot be deleted")
            if shared.is_spawn_branch_root(md):
                raise NodeDeletionError(
                    f"{nid!r} opens an agent branch; delete the call that spawned it")
            if md.get("covers_ids") is not None:
                raise NodeDeletionError(f"{nid!r} is a compaction summary")
            if md.get("function") in ("attach", "merge"):
                raise NodeDeletionError(f"{nid!r} is {md.get('function')} machinery")

        # Everything a target owns goes with it: its caller subtree, and
        # for each owned node (not the targets themselves) its
        # conversation successors too — an agent branch under a call is
        # that call's work, not the next turn.
        doomed: dict[str, None] = dict.fromkeys(targets)
        stack = list(targets)
        while stack:
            cur = stack.pop()
            kids = list(idx.children_by_caller.get(cur, []))
            if cur not in targets:
                kids += idx.children_by_predecessor.get(cur, [])
            for kid in kids:
                if kid not in doomed and kid in nodes:
                    doomed[kid] = None
                    stack.append(kid)

        def survivor_above(nid):
            """Nearest predecessor of ``nid`` that survives (or None)."""
            seen: set = set()
            cur = nid
            while cur and cur in doomed and cur not in seen:
                seen.add(cur)
                cur = shared._node_conv_predecessor(nodes[cur]) if cur in nodes else None
            return cur if cur not in doomed else None

        reparented = [{"id": kid, "old": nid, "new": survivor_above(nid)}
                      for nid in doomed for kid in idx.children_by_predecessor.get(nid, []) if kid not in doomed]

        old_head = idx.head_id
        new_head = survivor_above(old_head) if old_head in doomed else old_head

        meta = session_log.read_meta()
        branches = dict(meta.get("branches") or {})
        branch_moves = []
        for nid in doomed:
            if nid not in branches:
                continue
            entry = branches.pop(nid)
            to = survivor_above(nid)
            if to is not None and to not in branches:
                branches[to] = entry
            else:
                to = None
            branch_moves.append({"from": nid, "to": to, "entry": entry})

        # The record with a branch's settings follows too, or the next message would go on another branch's.
        refs = dict(meta.get("branch_refs") or {})
        ends = {ref.get("head_id") for ref in refs.values()} | {row["new"] for row in reparented}
        ref_moves = []
        for branch_id, ref in refs.items():
            old = ref.get("head_id")
            if old not in doomed:
                continue
            to = survivor_above(old)
            if branch_id != meta.get("active_branch_id") and (
                    to is None or to in ends or any(kid not in doomed for kid in idx.children_by_predecessor.get(to, []))):
                continue        # nothing of this branch is left
            refs[branch_id] = {**ref, "head_id": to}
            ref_moves.append({"branch": branch_id, "from": old, "to": to})

        with session_log.writing() as w:
            session_log.delete_nodes(list(doomed))
            meta["branches"] = branches
            meta["branch_refs"] = refs
            meta["head_id"] = new_head
            self._store_meta(session_log, idx, meta)
            if new_head is None and old_head in doomed:
                tips = self.list_branches(session_id)
                if tips:
                    meta = session_log.read_meta()
                    meta["head_id"] = new_head = tips[0]["head_msg_id"]
                    self._store_meta(session_log, idx, meta)
            return {"session_id": session_id, **note_deletion(
                w, doomed, op_id, targets=targets, reparented=reparented, head={"old": old_head, "new": new_head},
                branch_moves=branch_moves, ref_moves=ref_moves)}

    def restore_deleted_nodes(self, session_id: str, op_id: str) -> dict:
        """Undo the deletion ``op_id``; returns what it had changed.

        Edges and HEAD are restored only where nothing has moved them
        since: a successor that was re-pointed again, or a HEAD the user
        moved on from, keeps its newer value.
        """
        with self._opened_for_write(session_id) as pair:
            if pair is None:
                raise NodeDeletionError(f"unknown session {session_id!r}")
            session_log, idx = pair
            held = session_log.items("op").get(deletion_key(op_id))
            if held is None or held["state"] == "undone":
                raise NodeDeletionError(f"unknown delete {op_id!r}")
            journal = held["facts"]
            if held["state"] != "done" or journal["created_at"] < shared.time.time() - UNDO_FOR:
                raise NodeDeletionError(f"{op_id!r} was deleted more than a day ago and cannot be restored")
            was = {row["id"]: idx.nodes_by_id.get(row["id"]) for row in journal.get("reparented") or []}
            moved = {row["id"]: was[row["id"]].predecessor for row in journal.get("reparented") or []
                     if was[row["id"]] is not None and was[row["id"]].predecessor != row["new"]}
            session_log.bring_back([nid for nid in journal["deleted"] if nid not in idx.nodes_by_id])
            for nid, predecessor in moved.items():
                session_log.patch_node(nid, {"predecessor": predecessor})
            meta = session_log.read_meta()
            head = journal.get("head") or {}
            if meta.get("head_id") == head.get("new"):
                meta["head_id"] = head.get("old")
            branches = dict(meta.get("branches") or {})
            for move in journal.get("branch_moves") or []:
                to = move.get("to")
                if to and branches.get(to) == move.get("entry"):
                    branches.pop(to)
                branches.setdefault(move["from"], move.get("entry"))
            meta["branches"] = branches
            refs = dict(meta.get("branch_refs") or {})
            for move in journal.get("ref_moves") or []:
                if (ref := refs.get(move["branch"])) and ref.get("head_id") == move["to"]:
                    refs[move["branch"]] = {**ref, "head_id": move["from"]}
            meta["branch_refs"] = refs
            with session_log.writing() as w:
                self._store_meta(session_log, idx, meta)
                w.put("op", deletion_key(op_id), {**held, "state": "undone", "facts": {}})
        return {"op_id": op_id, "session_id": session_id, **journal}
