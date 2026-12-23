"""The graph of a stored conversation, read where it is asked.

``NodeStore.load`` returns one. It answers what :class:`~.nodes.Graph` answers,
each question by an index of the record (``conversation.py``), so preparing a
request reads the messages since the summary in effect and the calls under
them, however long the conversation is. What was read stays as it was for as
long as the graph is held. Only going through all of ``nodes`` reads all of
them.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, Iterable, Optional, TYPE_CHECKING

from .nodes import NOT_ENDED, Call, Graph, is_spawn_branch_root
from .reading.summaries import active_summary_for_chain, is_summary, summary_covers_ids

if TYPE_CHECKING:
    from .conversation import Conversation


class _Nodes(Mapping[str, Call]):
    """The stored nodes by id, and those added to this graph alone."""

    def __init__(self, conversation: "Conversation", added: Mapping[str, Call]) -> None:
        self._stored, self._added = conversation.nodes_by_id, added

    def get(self, id: Any, default: Any = None) -> Any:
        return self._added.get(id) or self._stored.get(id, default)

    def __getitem__(self, id: str) -> Call:
        found = self.get(id)
        if found is None:
            raise KeyError(id)
        return found

    def __contains__(self, id: object) -> bool:
        return id in self._added or id in self._stored

    def __iter__(self) -> Iterator[str]:
        yield from self._stored
        yield from self._added

    def __len__(self) -> int:
        return len(self._stored) + len(self._added)


class StoredGraph(Graph):
    def __init__(self, conversation: "Conversation", added: tuple[Call, ...] = ()) -> None:
        self.conversation = conversation
        self._added = {node.id: node for node in added}
        self.nodes = _Nodes(conversation, self._added)  # type: ignore[assignment]
        self.retracted = conversation.hidden
        #: Asked once: what is written later is no part of this graph.
        self._next_seq = max(conversation.last_seq(), *(node.seq for node in added), -1) + 1

    def with_node(self, node: Call) -> "StoredGraph":
        if node.id in self.nodes:
            raise ValueError(f"Node id {node.id!r} already in graph")
        if node.seq < 0:
            node.seq = self._next_seq
        return StoredGraph(self.conversation, (*self._added.values(), node))

    def add(self, node: Call) -> Call:
        raise TypeError("a stored conversation is written through its store; with_node() adds to a graph alone")

    def update(self, node_id: str, **fields: Any) -> Call:
        raise TypeError("a stored conversation is written through its store")

    def last(self) -> Optional[Call]:
        return max(self._added.values(), key=lambda node: node.seq) if self._added else self.conversation.newest_node()

    @property
    def _last_id(self) -> Optional[str]:
        last = self.last()
        return None if last is None else last.id

    def last_seq(self) -> int:
        return self._next_seq - 1

    def called_by(self, node_id: str) -> list[Call]:
        stored = [self.conversation.nodes_by_id[id] for id in self.conversation.children_by_caller.get(node_id, ())]
        return [*stored, *(node for node in self._added.values() if node.caller == node_id)]

    def newest_message(self, max_seq: int) -> Optional[Call]:
        # An edge to a node that is not here says no number; its id tells ROOT from another conversation.
        found = next((node for node in self.conversation.newest(
            "n.id<>'ROOT' AND n.caller IS NULL AND n.kind IS NULL AND n.n<=?", (max_seq,))
                      if node.caller in ("", "ROOT")), None)
        added = [node for node in self._added.values() if node.caller in ("", "ROOT") and node.seq <= max_seq
                 and not is_summary(node)]
        return max([*added, *([found] if found is not None else ())], key=lambda node: node.seq, default=None)

    def below(self, ids: Iterable[str]) -> list[Call]:
        members, found = set(ids), []
        level = [self.nodes[id] for id in members if id in self.nodes and not self._is_root(id)]
        while level:
            called = [*self.conversation.called_from([node.seq for node in level]),
                      *(node for node in self._added.values() if any(node.caller == each.id for each in level))]
            level = [node for node in called if node.id not in members and not is_spawn_branch_root(node.metadata)]
            members.update(node.id for node in level)
            found += level
        return found

    def backwards(self, upto: Optional[int] = None) -> Iterator[Call]:
        yield from sorted((node for node in self._added.values() if upto is None or node.seq <= upto),
                          key=lambda node: node.seq, reverse=True)
        yield from self.conversation.newest("n.n<=?", (self._next_seq if upto is None else upto,))

    def named(self, name: str) -> Iterator[Call]:
        yield from (node for node in self._added.values() if node.name == name)
        yield from self.conversation.named(name)

    def running(self) -> list[Call]:
        return [node for node in self.conversation.open_nodes() if (node.metadata or {}).get("status") in NOT_ENDED]

    def messages(self) -> list[Call]:
        return [*self.conversation.beside_calls(), *(node for node in self._added.values() if not node.is_code())]

    def leads_back(self, from_id: str, to_id: str) -> bool:
        return self.conversation.leads_back(from_id, to_id)

    def summaries(self) -> list[Call]:
        return [*self.conversation.summaries(), *(node for node in self._added.values() if is_summary(node))]

    def in_effect(self, head_id: str, max_seq: Optional[int] = None) -> tuple[list[Call], Optional[Call], int]:
        conversation = self.conversation
        # A summary whose messages are no one stretch of a chain, or that is only here, has no index.
        if conversation.has_loose_summaries() or any(is_summary(node) for node in self._added.values()):
            return self._in_effect_with_added(head_id, max_seq)
        span = conversation.summary_on(head_id, max_seq)
        if span is None:
            return conversation.chain(head_id), None, -1
        n, first, last = span
        after = conversation.chain(head_id, after=last)
        before = conversation.before(first)
        summary = conversation.node_at(n)
        return [*(conversation.chain(before) if before else ()), *after], summary, first

    def _in_effect_with_added(self, head_id: str, max_seq: Optional[int]) -> tuple[list[Call], Optional[Call], int]:
        """By the ids alone, so that no message a summary stands for is read."""
        numbers = self.conversation.chain_numbers(head_id)
        chain = [(id, n) for id, n in numbers if max_seq is None or n <= max_seq]
        summary = active_summary_for_chain(self, [id for id, _n in chain], max_seq=max_seq)
        covered = set(summary_covers_ids(summary) or ()) if summary is not None else set()
        kept = {node.id: node for node in self.conversation.nodes_at([n for id, n in numbers if id not in covered])}
        return [kept[id] for id, _n in numbers if id in kept], summary, min((n for id, n in chain if id in covered), default=-1)



__all__ = ["StoredGraph"]
