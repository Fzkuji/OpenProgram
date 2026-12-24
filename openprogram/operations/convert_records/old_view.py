"""What the old form of a conversation meant: its branches, what was withdrawn, and which messages a summary replaces.

These rules stood in ``state/store/session/session_store/branches.py``,
``branch_config.py``, ``rewind_view.py`` and ``context_commit/``. They are kept
here because the converter alone still reads the old form.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Container, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openprogram.state.store.record.old_form import names_in

from .old_log import OldConversation

Node = dict[str, Any]

_ROOT = "ROOT"
#: Of the newest so many commits, the merges say which branches they took in.
_COMMITS_READ = 50


@dataclass
class Tip:
    """One branch: where it ends, and what was known of it."""

    key: str                    # its id
    head: str
    record: dict[str, Any] = field(default_factory=dict)    # name, archived, counters, times
    ref: dict[str, Any] = field(default_factory=dict)       # settings, parent, scheduled task; empty for one never recorded


def facts(node: Node) -> dict[str, Any]:
    found = node.get("metadata")
    return found if isinstance(found, dict) else {}


def is_root(node: Node) -> bool:
    """The first node of every old conversation held its place only."""
    return node.get("id") == _ROOT or facts(node).get("display") == "root"


def edge(node: Node, name: str) -> str | None:
    """``predecessor`` or ``caller``; nothing where it named the root."""
    found = node.get(name)
    return found if isinstance(found, str) and found and found != _ROOT else None


def extra_of(node: Node) -> dict[str, Any]:
    """What a node kept in ``extra``; empty when it cannot be read."""
    extra = facts(node).get("extra")
    if isinstance(extra, str) and extra:
        try:
            extra = json.loads(extra)
        except ValueError:
            return {}
    return extra if isinstance(extra, dict) else {}


def _goes_on(node: Node) -> bool:
    """Whether the next message of the main line could follow this node."""
    return not (node.get("role") == "code" or is_root(node) or facts(node).get("display") == "runtime"
                or str(node.get("name") or "").startswith("context/") or _begins_a_helper(node))


def _begins_a_helper(node: Node) -> bool:
    return bool(facts(node).get("spawn_branch_root")) or facts(node).get("source") == "agent_spawn"


def _mend(nodes: list[Node]) -> None:
    """Where the message before one was on a damaged line, the main line goes on from the nearest earlier one.

    The chain would end there otherwise, and everything before it be out of reach. ``unreadable_before`` tells the
    chat to say so. A summary goes on standing for those of its messages that are left.
    """
    there = {node.get("id") for node in nodes}
    for node in nodes:
        if isinstance(covers := facts(node).get("covers_ids"), list):
            node["metadata"] = {**facts(node), "covers_ids": [id for id in covers if id in there] or covers}
    last, beside = None, set()      # the main line's newest message, and what belongs to calls and helpers
    for node in nodes:
        before = edge(node, "predecessor")
        if before is not None and before not in there and last is not None:
            before = node["predecessor"] = last
            node["metadata"] = {**facts(node), "unreadable_before": True}
        if edge(node, "caller") is not None or before in beside or _begins_a_helper(node):
            beside.add(node["id"])
        elif _goes_on(node):
            last = node["id"]


def branch_identity(session_id: str, head: str | None) -> str:
    return f"branch_{hashlib.sha256(f'{session_id}{chr(0)}{head or _ROOT}'.encode()).hexdigest()[:16]}"


class OldView:
    """Answers about one conversation, from its folded logs."""

    def __init__(self, old: OldConversation, session_id: str) -> None:
        self.old, self.meta, self.session_id = old, old.meta, session_id
        if old.damaged:
            _mend(old.nodes)
        self.nodes: dict[str, Node] = {str(node["id"]): node for node in old.nodes if not is_root(node)}
        self._after: dict[str, list[str]] = {}
        self._called: dict[str, list[str]] = {}
        for id, node in self.nodes.items():
            for name, found in (("predecessor", self._after), ("caller", self._called)):
                to = edge(node, name)
                if to is not None:
                    found.setdefault(to, []).append(id)
        self.hidden = {id for id in self.meta.get("rewind_hidden_nodes") or () if id in self.nodes} | {
            id for id, node in self.nodes.items() if facts(node).get("rewound")}
        self.retired = set(self.meta.get("rewind_hidden_heads") or ())
        self.commits = _commits(old.folder)
        self.merged = set(self.meta.get("merged_heads") or ()) | self._merged_in_commits()
        self.refs = {key: ref for key, ref in (self.meta.get("branch_refs") or {}).items()
                     if isinstance(ref, dict) and ref.get("status") != "aborted"}
        self.head = self._head()

    def _head(self) -> str | None:
        """The last message of the branch on screen. An old head on a call means the reply that made it."""
        head = self.meta.get("head_id") or self.meta.get("last_node_id")
        if head and head not in self.nodes:
            # Its line was damaged, or it was never written.
            head = next((str(node["id"]) for node in reversed(self.old.nodes)
                         if edge(node, "caller") is None and _goes_on(node)), None) if self.old.damaged else None
        seen: set[str] = set()
        while head and head not in seen:
            seen.add(head)
            node = self.nodes[head]
            caller = edge(node, "caller")
            if node.get("role") != "code" or edge(node, "predecessor") or caller not in self.nodes:
                break
            head = caller
        return head

    # -- chains ----------------------------------------------------------------

    def line(self, head: str | None) -> list[str]:
        """Every message up to ``head``, first to last, also the withdrawn ones."""
        found: list[str] = []
        seen: set[str] = set()
        while head and head in self.nodes and head not in seen:
            seen.add(head)
            found.append(head)
            head = edge(self.nodes[head], "predecessor")
        return found[::-1]

    def chain(self, head: str | None) -> list[str]:
        """The messages a branch shows."""
        if not head or head in self.hidden or head in self.retired:
            return []
        return [id for id in self.line(head) if id not in self.hidden]

    # -- branches --------------------------------------------------------------

    def record_of(self, key: str) -> dict[str, Any]:
        """What was known of a recorded branch: at its tip, or kept on it when another one ends there too."""
        ref, named = self.refs[key], self.meta.get("branches") or {}
        tip = ref.get("head_id")
        shared = any(other != key and found.get("head_id") == tip for other, found in self.refs.items())
        if tip in named and (not shared or key == self.meta.get("active_branch_id")):
            return _as_record(named[tip])
        return _as_record(ref.get("label"))

    def tips(self) -> list[Tip]:
        """The branches a person could choose."""
        named = self.meta.get("branches") or {}
        recorded = {ref.get("head_id") for ref in self.refs.values()}
        talk = dict.fromkeys(id for id, node in self.nodes.items() if id not in self.hidden and self._in_talk(node))
        found: list[Tip] = []
        passed: set[str] = set()
        for id in talk:
            node = self.nodes[id]
            if id in self.retired:
                continue
            further = [other for other in self._after.get(id, ()) if other in talk and not self._opens_a_task(node, other)]
            waits = id == self.head and all(self.nodes[other].get("role") == "user" for other in further)
            if further and not waits:
                passed.add(id)
                continue
            if id not in self.merged and id not in recorded and not self._is_being_written(id, talk, recorded):
                found.append(Tip(branch_identity(self.session_id, id), id, _as_record(named.get(id))))
        for key, ref in self.refs.items():
            head = ref.get("head_id")
            if (head in self.nodes and head not in self.hidden and head not in self.retired and head not in self.merged
                    and not (len(recorded) == 1 and head in passed)):
                found.append(Tip(key, head, self.record_of(key), ref))
        return [tip for tip in found if not tip.head.startswith("summary_")]

    def _in_talk(self, node: Node) -> bool:
        """Whether a node is a message of the conversation, and not a card beside it."""
        about, role = facts(node), node.get("role")
        if (about.get("structural") or about.get("display") == "root" or about.get("function") == "attach"
                or (about.get("display") == "runtime" and role != "user")
                or str(node.get("name") or "").startswith("context/")):
            return False
        caller = edge(node, "caller")
        if role == "code":
            return caller is None and bool(node.get("name") or about.get("function"))
        if role not in ("user", "llm"):
            return False
        called_by = self.nodes.get(caller) if caller else None
        return called_by is None or called_by.get("role") in ("user", "llm")

    def _opens_a_task(self, node: Node, other: str) -> bool:
        """The first message of a scheduled task leaves a branch without ending it."""
        return facts(self.nodes[other]).get("source") == "scheduler" and facts(node).get("source") != "scheduler"

    def _is_being_written(self, id: str, talk: Container[str], recorded: set[Any]) -> bool:
        """The message of a turn that had not moved its branch yet."""
        node = self.nodes[id]
        return (node.get("role") == "user" and self.head is not None and node.get("predecessor") == self.head
                and self.head in recorded and not any(other in talk for other in self._after.get(id, ())))

    # -- merges and commits ----------------------------------------------------

    def _merged_in_commits(self) -> set[str]:
        """Branches a merge took in: the heads of the further parents of a commit."""
        by_id = {commit["id"]: commit for commit in self.commits}
        newest = sorted(self.commits, key=lambda commit: commit.get("created_at") or 0, reverse=True)[:_COMMITS_READ]
        return {head for commit in newest for parent in (commit.get("commit_parents") or ())[1:]
                if (head := (by_id.get(parent) or {}).get("head_node_id"))}

    # -- summaries -------------------------------------------------------------

    def covered(self, node: Node) -> list[str] | None:
        """The messages a summary replaces, first to last; empty when no branch holds them all, ``None`` for any other node."""
        covers = facts(node).get("covers_ids")
        if not isinstance(covers, (list, tuple)) or not covers:
            return None
        wanted = {str(id) for id in covers if str(id) != node["id"] and str(id) in self.nodes}
        # A call goes with the reply that made it.
        wanted = {id for id in wanted if edge(self.nodes[id], "caller") not in wanted}
        for last in sorted(wanted, key=lambda id: self.nodes[id].get("seq", -1), reverse=True):
            line = self.line(last)
            if wanted <= set(line):
                return [id for id in line if id in wanted]
        return []


def _as_record(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {"name": value} if value else {}


def _commits(folder: Path) -> list[dict[str, Any]]:
    """What the context of a request was made of, one file for each turn that kept it. Oldest first."""
    found = []
    commits = folder / "context" / "commits"
    for path in (commits / name for name in names_in(commits) if name.endswith(".json")):
        try:
            commit = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if isinstance(commit, dict) and commit.get("id"):
            found.append(commit)
    return sorted(found, key=lambda commit: commit.get("created_at") or 0)


__all__ = ["OldView", "Tip", "branch_identity", "edge", "extra_of", "facts", "is_root"]
