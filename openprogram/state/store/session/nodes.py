"""The persisted session DAG node schema.

Every node is a ``Call`` — one recorded event where some role produced
something. The data structure is the same regardless of who acted:

    role="user"   ─ a user-typed message      output = the text
    role="llm"    ─ one LLM call              input  = prompt info
                                              output = reply
                                              reads  = context node ids
    role="code"   ─ one function invocation   input  = arguments
                                              output = result

Edges (dag/overview.md §3 — two edges, never conflated):
  - ``predecessor``  conversation chain: who I follow in chat order.
                     Single inbound per node. The session's first node
                     and explicit root forks carry the ``"ROOT"``
                     sentinel; spawn branch roots carry None.
  - ``caller``       sub-call nesting: who invoked me to execute.
                     ``"ROOT"`` or ``""`` on chain-level turns; only a
                     node inside an Agent method's execution
                     subtree names another call.
  - ``reads``        context edges. For LLM calls: the prior nodes
                     whose content shaped this prompt. Stored as a
                     list of ids on the node itself; not derived.

Time order is ``seq`` alone — never an edge. No tree, no containers:
nesting is expressed by ``caller``, chat order by ``predecessor``.

This module is the schema the session store persists: the role
constants, the ``Call`` node, and ``Graph``, the in-memory append-only
container. Which nodes a call can see is computed over a graph in
``openprogram.state.store.session.reading.visibility``.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Optional

if TYPE_CHECKING:
    from openprogram.state.store.session.record_form import RecordSource


# Role constants


ROLE_USER = "user"
ROLE_LLM = "llm"
ROLE_CODE = "code"

VALID_ROLES = {ROLE_USER, ROLE_LLM, ROLE_CODE}


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


# Call: the one and only node type


@dataclass
class Call:
    """One DAG node. Uniform across user input / LLM call / code call.

    Three things to know about a Call:

      WHO did it          ─ role + name
      WHAT they did       ─ input + output
      WHERE it fits       ─ seq (time order) + caller (caller)
                            + reads (context references)

    Fields:
      id:           unique node id
      created_at:   wall-clock seconds (human-readable; do NOT use for
                    sort — same-millisecond appends would tie)
      seq:          monotonically increasing integer, assigned at
                    append-time. -1 until stored. This is the
                    canonical time ordering — sort nodes by seq.

      role:         "user" | "llm" | "code"
      name:         specific actor — model id / function name / username
      input:        what was given to this actor — prompt blocks /
                    arguments dict / question text / None
      output:       what the actor produced — reply text / return value /
                    answer / None

      caller: id of the Call that invoked me. Empty string at the
                    very root. (DAG edge: caller → callee)
      reads:        ids of nodes whose content went into this call's
                    prompt. [] when not applicable. (DAG edge: context)

      metadata:     freeform passthrough for adapter-only fields
                    (source channel, attachments manifest, expose
                    setting, duration, error status, …)
    """

    id: str = field(default_factory=_new_id)
    created_at: float = field(default_factory=time.time)
    seq: int = -1   # assigned by Graph.add() / GraphStore.append()

    role: str = ""
    name: str = ""
    input: Any = None
    output: Any = None

    caller: str = ""
    # Conversation-chain parent (dag/overview.md). Top-level
    # schema field, the ONLY place the conv edge lives. ``None`` on the
    # session's first node and on spawn branch roots.
    predecessor: Optional[str] = None
    reads: list[str] = field(default_factory=list)

    metadata: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    # Convenience role checks — concise call sites.
    def is_user(self) -> bool:
        return self.role == ROLE_USER

    def is_llm(self) -> bool:
        return self.role == ROLE_LLM

    def is_code(self) -> bool:
        return self.role == ROLE_CODE

    # Backward-compat property accessors
    # Old code references UserMessage.content / ModelCall.model /
    # ModelCall.system_prompt / FunctionCall.function_name /
    # FunctionCall.arguments / FunctionCall.result. These map onto
    # unified Call fields. New code should use ``output`` / ``name`` /
    # ``input`` directly.

    @property
    def content(self) -> Any:
        """Legacy UserMessage.content — same as ``output``."""
        return self.output

    @property
    def model(self) -> str:
        """Legacy ModelCall.model — same as ``name``."""
        return self.name

    @property
    def system_prompt(self) -> Optional[str]:
        """Legacy ModelCall.system_prompt — pulled from input.system."""
        if isinstance(self.input, dict):
            v = self.input.get("system")
            return v if v else None
        return None

    @property
    def function_name(self) -> str:
        """Legacy FunctionCall.function_name — same as ``name``."""
        return self.name

    @property
    def arguments(self) -> dict:
        """Legacy FunctionCall.arguments — same as ``input`` (defaults to {})."""
        return self.input if isinstance(self.input, dict) else {}

    @property
    def result(self) -> Any:
        """Legacy FunctionCall.result — same as ``output``."""
        return self.output


class _StoredField:
    """``Call.<name>`` of a node whose value is still in the record: read from
    there on first access. A node that has the value itself never comes here."""

    def __init__(self, name: str, default: Any):
        self.name = name
        self.default = default

    def __get__(self, node: Optional[Call], _owner: type) -> Any:
        if node is None:
            return self.default
        source = node.__dict__.get("_source")
        if source is None:
            raise AttributeError(self.name)
        # A writer that set the field meanwhile keeps what it set.
        return node.__dict__.setdefault(self.name, source.value(self.name))


#: The fields of a node that can be left in the record (``stored_call``).
STORED_FIELDS = ("input", "output", "reads")
for _name in STORED_FIELDS:
    setattr(Call, _name, _StoredField(_name, None))


def stored_call(fields: dict[str, Any], source: RecordSource) -> Call:
    """A node of a conversation. What ``fields`` lacks of ``STORED_FIELDS`` is
    read from its record when it is asked for."""
    node = object.__new__(Call)
    fields["_source"] = source
    node.__dict__ = fields
    return node


def changed_at(node: Call) -> Any:
    """What is another one after each change of a node: its stamp, or its content where nobody stamps it."""
    source = node.__dict__.get("_source")
    if source is None or source.open:
        return node.input, node.output, node.metadata
    return source.changed


def read_texts(nodes: Iterable[Call]) -> None:
    """Read the stored texts of all these nodes in one pass, before each is asked for."""
    unread = [source for node in nodes
              if (source := node.__dict__.get("_source")) is not None and not source.is_read()]
    if unread:
        from openprogram.state.store.session.record_form import read_together
        read_together(unread)


def with_texts(select: Callable[[], list[Call]]) -> list[Call]:
    """The nodes ``select`` finds in an opened conversation, their texts read in one pass."""
    nodes = select()
    read_texts(nodes)
    return nodes


# Node is an alias for backward import compatibility.
Node = Call


# A call and what the model saw of it
#
# The node of an ordinary tool's call holds what the model sent (``input``)
# and what it read (``output``). An Agent method called as a tool writes its
# node itself, with the arguments it ran with and the value it returned;
# that can differ from what the model sent and read (defaults filled in, text
# masked or hidden). The model's side then stands beside it.

#: ``{"name", "input", "result"}``: the model's side of a call whose node is
#: the tool's own record. ``result`` is missing until the model read one, and
#: ``name`` is another than the node's when the model called the tool through
#: one that runs the tool its arguments name (``program``).
MODEL_CALL = "model_call"

#: The call of the model a node was written in, when the node is not that
#: call's record: an Agent an ordinary tool asked, a Program that code ran.
#: The model read the call's result, not this.
WITHIN_CALL = "within_tool_call_id"

_AT_WORK = frozenset({"running", "pending", "streaming"})


def call_as_read(node: Call) -> "tuple[str, Any, Any] | None":
    """``(name, arguments, result)`` of a model's call as it made it and read it.

    None for a node no model called for, and while the model has no result.
    """
    md = node.metadata or {}
    if not node.is_code() or not md.get("tool_call_id"):
        return None
    seen = md.get(MODEL_CALL)
    if isinstance(seen, dict):
        return (seen.get("name") or node.name, seen.get("input", node.input), seen["result"]) if "result" in seen else None
    if node.output is None and md.get("status") in _AT_WORK:
        return None
    return node.name, node.input, node.output


def model_side(node: Call, **seen: Any) -> dict[str, Any]:
    """The change of ``metadata`` that adds ``seen`` (``name``, ``input``,
    ``result``) to what is recorded of the model's side of a call."""
    return {MODEL_CALL: {**((node.metadata or {}).get(MODEL_CALL) or {}), **seen}}


# Backward-compat factory functions
#
# Old code says ``UserMessage(content="...")`` / ``ModelCall(model=...)`` /
# ``FunctionCall(function_name=...)``. These wrappers return a Call so
# existing call sites keep working. ``x.is_user()`` etc.
# is intentionally NOT supported — use ``x.is_user()`` / ``x.is_llm()`` /
# ``x.is_code()`` for role checks.


def UserMessage(content: str = "", **kwargs) -> Call:
    """Construct a user-role Call. Backward-compat shim."""
    return Call(role=ROLE_USER, output=content, **kwargs)


def ModelCall(
    *,
    model: str = "",
    reads: Optional[list[str]] = None,
    output: Any = None,
    system_prompt: Optional[str] = None,
    **kwargs,
) -> Call:
    """Construct an llm-role Call. Backward-compat shim."""
    inp = {"system": system_prompt} if system_prompt else None
    return Call(
        role=ROLE_LLM,
        name=model,
        input=inp,
        output=output,
        reads=list(reads or []),
        **kwargs,
    )


def FunctionCall(
    *,
    function_name: str = "",
    arguments: Optional[dict] = None,
    result: Any = None,
    caller: str = "",
    **kwargs,
) -> Call:
    """Construct a code-role Call. Backward-compat shim."""
    return Call(
        role=ROLE_CODE,
        name=function_name,
        input=arguments or {},
        output=result,
        caller=caller,
        **kwargs,
    )


def is_spawn_branch_root(meta: Optional[dict]) -> bool:
    """Whether a node's metadata marks the first node of a spawned Agent's own branch."""
    if not isinstance(meta, dict):
        return False
    return bool(meta.get("spawn_branch_root")) or meta.get("source") == "agent_spawn"


# Graph container


#: The words of ``metadata.status`` for a node that is still at work or waits.
NOT_ENDED = frozenset({"queued", "pending", "running", "streaming", "pausing", "cancelling",
                       "paused", "suspended", "reconciliation_required"})


class Graph:
    """In-memory store. Append-only. Existing nodes never mutate."""

    def __init__(self):
        self.nodes: dict[str, Call] = {}
        self._next_seq: int = 0
        # Ids a rewind retracted from the conversation; they stay stored.
        self.retracted: frozenset[str] = frozenset()

    def add(self, node: Call) -> Call:
        """Append ``node`` to the graph. Assigns ``node.seq`` if it
        hasn't been set (seq < 0). Raises if the id is already present."""
        if node.id in self.nodes:
            raise ValueError(f"Node id {node.id!r} already in graph")
        if node.seq < 0:
            node.seq = self._next_seq
            self._next_seq += 1
        else:
            self._next_seq = max(self._next_seq, node.seq + 1)
        self.nodes[node.id] = node
        return node

    def update(self, node_id: str, **fields: Any) -> Call:
        """In-place update of an existing node (used at Agent method
        exit to fill ``output`` / status into the placeholder appended
        at entry). DAG-purists: this is intentional — function-call
        nodes are append-on-entry / fill-on-exit to support real-time
        observation; everything else is append-only."""
        if node_id not in self.nodes:
            raise KeyError(f"Node id {node_id!r} not in graph")
        node = self.nodes[node_id]
        for k, v in fields.items():
            if k == "metadata" and isinstance(v, dict):
                node.metadata = {**(node.metadata or {}), **v}
            else:
                setattr(node, k, v)
        return node

    @property
    def _last_id(self) -> Optional[str]:
        """Highest-seq node id, or None if graph is empty.
        Kept for backward compat — new code should sort by seq directly."""
        if not self.nodes:
            return None
        return max(self.nodes.values(), key=lambda n: n.seq).id

    # Convenience builders — all return Call.

    def add_user_message(self, content: str) -> Call:
        return self.add(Call(role=ROLE_USER, output=content))

    def add_model_call(
        self,
        *,
        model: str,
        reads: list[str],
        system_prompt: Optional[str] = None,
        output: Optional[str] = None,
        caller: str = "",
    ) -> Call:
        unknown = [r for r in reads if r not in self.nodes]
        if unknown:
            raise ValueError(f"ModelCall.reads contains unknown ids: {unknown}")
        node = Call(
            role=ROLE_LLM,
            name=model,
            input={"system": system_prompt} if system_prompt else None,
            output=output,
            reads=list(reads),
            caller=caller,
        )
        return self.add(node)

    def add_function_call(
        self,
        *,
        function_name: str,
        arguments: dict,
        caller: str,
        result: Any = None,
    ) -> Call:
        # ``caller`` may reference a node id that doesn't yet exist
        # (parent Agent method whose own node is appended after
        # its children). We don't enforce presence — read-side code does
        # the resolution.
        node = Call(
            role=ROLE_CODE,
            name=function_name,
            input=arguments,
            output=result,
            caller=caller,
        )
        return self.add(node)

    # --- Lookups ---------------------------------------------------

    def __getitem__(self, node_id: str) -> Call:
        return self.nodes[node_id]

    def __contains__(self, node_id: str) -> bool:
        return node_id in self.nodes

    def __len__(self) -> int:
        return len(self.nodes)

    def last(self) -> Optional[Call]:
        """Most recently appended node, by seq."""
        if not self.nodes:
            return None
        return max(self.nodes.values(), key=lambda n: n.seq)

    # --- What a request and its readers ask ------------------------
    #
    # ``stored_graph.StoredGraph`` answers the same questions from the record
    # of a conversation, by an index and not by looking at every node.

    def last_seq(self) -> int:
        """The seq of the newest node; -1 for none."""
        return max((node.seq for node in self.nodes.values()), default=-1)

    def called_by(self, node_id: str) -> list[Call]:
        """The nodes this one called, in seq order."""
        return [node for node in self if node.caller == node_id]

    def newest_message(self, max_seq: int) -> Optional[Call]:
        """The newest node that nothing called, at or below ``max_seq``: the
        tip of a conversation that has one branch. No conversation goes on
        from a summary."""
        return max((node for node in self.nodes.values() if node.seq <= max_seq and node.id != "ROOT"
                    and node.caller in ("", None, "ROOT") and not (node.metadata or {}).get("covers_ids")), key=lambda node: node.seq, default=None)

    def below(self, ids: Iterable[str]) -> list[Call]:
        """What these nodes called, and what that called in turn. Not what
        ROOT calls, and no branch that a call opened: its result comes back
        by itself, and what happened in it is not the caller's."""
        children: dict[str, list[Call]] = {}
        for node in self.nodes.values():
            if node.caller:
                children.setdefault(node.caller, []).append(node)
        members, found = set(ids), []
        todo = [node_id for node_id in members if not self._is_root(node_id)]
        while todo:
            for child in children.get(todo.pop(), ()):
                if child.id not in members and not is_spawn_branch_root(child.metadata):
                    members.add(child.id)
                    found.append(child)
                    todo.append(child.id)
        return found

    def _is_root(self, node_id: str) -> bool:
        node = self.nodes.get(node_id)
        return node is not None and (node.metadata or {}).get("display") == "root"

    def summaries(self) -> list[Call]:
        """The compaction summaries, in seq order."""
        return [node for node in self if (node.metadata or {}).get("covers_ids")]

    def chain(self, head_id: Optional[str]) -> list[Call]:
        """The messages that lead to ``head_id``, oldest first, itself included."""
        found: dict[str, Call] = {}
        while head_id and head_id not in found and (node := self.nodes.get(head_id)) is not None:
            found[head_id] = node
            head_id = node.predecessor
        return list(found.values())[::-1]

    def in_effect(self, head_id: str, max_seq: Optional[int] = None) -> tuple[list[Call], Optional[Call], int]:
        """What a request on ``head_id`` reads of its chain: the messages no
        summary stands for, the summary in effect, and the seq of the first
        message it stands for (``reading.summaries.active_summary_for_chain``)."""
        from openprogram.state.store.session.reading.summaries import active_summary_for_chain, summary_covers_ids

        chain = self.chain(head_id)
        summary = active_summary_for_chain(
            self, [node.id for node in chain if max_seq is None or node.seq <= max_seq], max_seq=max_seq)
        if summary is None:
            return chain, None, -1
        covered = set(summary_covers_ids(summary) or ())
        return ([node for node in chain if node.id not in covered], summary,
                min(node.seq for node in chain if node.id in covered))

    def backwards(self, upto: Optional[int] = None) -> Iterator[Call]:
        """The nodes, newest first; those with a seq of at most ``upto``."""
        return (node for node in reversed(list(self)) if upto is None or node.seq <= upto)

    def named(self, name: str) -> Iterator[Call]:
        """The nodes with this name, newest first."""
        return (node for node in self.backwards() if node.name == name)

    def running(self) -> list[Call]:
        """The nodes whose work has not ended, in seq order."""
        return [node for node in self if (node.metadata or {}).get("status") in NOT_ENDED]

    def messages(self) -> list[Call]:
        """Every node but what a reply or a call made, in seq order."""
        return [node for node in self if not node.is_code() or node.caller in ("", None, "ROOT")]

    def leads_back(self, from_id: str, to_id: str) -> bool:
        """Whether ``to_id`` is on the chain that ends at ``from_id``."""
        return any(node.id == to_id for node in self.chain(from_id))

    @classmethod
    def of(cls, nodes: Iterable[Call]) -> "Graph":
        """The graph of these nodes."""
        found = cls()
        for node in nodes:
            found.nodes[node.id] = node
        found._next_seq = found.last_seq() + 1
        return found

    def with_node(self, node: Call) -> "Graph":
        """This graph and one node more; this one stays as it is."""
        other = Graph()
        other.nodes = dict(self.nodes)
        other._next_seq, other.retracted = self._next_seq, self.retracted
        other.add(node)
        return other

    def __iter__(self):
        """Iterate in seq order (oldest first). Note: insertion order
        may differ from seq order if nodes are added out of sequence
        (e.g. loaded from storage)."""
        return iter(sorted(self.nodes.values(), key=lambda n: n.seq))

    # --- Serialization ---------------------------------------------

    def to_dict(self) -> dict:
        return {
            "nodes": [n.to_dict() for n in self],
            "next_seq": self._next_seq,
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent,
                          ensure_ascii=False, default=str)

    @classmethod
    def from_dict(cls, data: dict) -> "Graph":
        g = cls()
        for raw in data.get("nodes", []):
            raw.pop("type", None)
            n = Call(**raw)
            g.nodes[n.id] = n
            if n.seq >= g._next_seq:
                g._next_seq = n.seq + 1
        if "next_seq" in data:
            g._next_seq = max(g._next_seq, data["next_seq"])
        return g


__all__ = [
    "Call",
    "Node",
    "Graph",
    "ROLE_USER",
    "ROLE_LLM",
    "ROLE_CODE",
    "VALID_ROLES",
    "MODEL_CALL",
    "WITHIN_CALL",
    "call_as_read",
    "model_side",
    "is_spawn_branch_root",
    "read_texts",
    "with_texts",
    "stored_call",
    "STORED_FIELDS",
    # Backward-compat factory shims (return Call):
    "UserMessage",
    "ModelCall",
    "FunctionCall",
]
