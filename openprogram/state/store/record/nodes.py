"""What reading a record returns."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, NamedTuple

from .schema import INPUT, OPEN, OUTPUT, SEEN_INPUT, SEEN_OUTPUT


@dataclass(slots=True)
class Node:
    """A message, a reply, a call or a summary. Times are whole milliseconds."""

    n: int                        # its number: what edges and references hold
    id: str                       # its public id
    role: str                     # user, llm or code
    kind: str | None              # 'summary', or nothing
    name: str | None              # the model, tool or user
    predecessor: int | None
    caller: int | None
    depth: int                    # its place on its chain
    created: int
    ended: int | None             # nothing while it is open
    status: str
    hidden: int | None            # stamp of the rewind or deletion that withdrew it
    changed: int                  # stamp of the last write that touched it
    brief: str | None             # one line for a closed card
    attrs: dict[str, Any]
    bodies: dict[int, Any] = field(default_factory=dict)    # by side, where they were asked for
    sizes: dict[int, int] = field(default_factory=dict)     # characters of a body, by side

    @property
    def open(self) -> bool:
        return self.status in OPEN

    @property
    def input(self) -> Any:
        return self.bodies.get(INPUT)

    @property
    def output(self) -> Any:
        return self.bodies.get(OUTPUT)

    @property
    def seen_input(self) -> Any:
        """The input as the model sent it."""
        return self.bodies[SEEN_INPUT] if SEEN_INPUT in self.bodies else self.bodies.get(INPUT)

    @property
    def seen_output(self) -> Any:
        """The output as the model first read it, after screening."""
        return self.bodies[SEEN_OUTPUT] if SEEN_OUTPUT in self.bodies else self.bodies.get(OUTPUT)


class Row(NamedTuple):
    """A node without content, for a map of the whole conversation."""

    n: int
    id: str
    role: str
    kind: str | None
    name: str | None
    predecessor: int | None
    caller: int | None
    depth: int
    status: str
    hidden: int | None
    changed: int
    brief: str | None


class File(NamedTuple):
    """A file beside the record: ``files/<stored>``."""

    stored: str
    name: str | None
    type: str | None
    size: int


@dataclass(slots=True)
class Part:
    """One piece of a message, in its order.

    Types written by the product: ``text``, ``thinking``, ``call``, ``steer``,
    ``file``, ``round``, ``view``. An unknown type is kept, and its ``text`` shown.
    """

    idx: int
    type: str
    text: str | None = None
    attrs: dict[str, Any] = field(default_factory=dict)
    node: Node | None = None      # the call, or the message that arrived during the turn
    file: File | None = None
    open: bool = False            # still written: ``text`` is what there is so far
    frame: int | None = None      # of an open part: the last piece ``text`` holds
    view: tuple[str, str | None] | None = None  # in a request: how the model reads this result by now

    @property
    def seen(self) -> Any:
        """The result of a call as the model reads it in this request."""
        if self.view is not None and self.view[1] is not None:
            return self.view[1]
        return self.node.seen_output if self.node is not None else None


@dataclass(slots=True)
class Message:
    """A node with its parts, or with the last of them."""

    node: Node
    parts: list[Part]

    @property
    def text(self) -> str:
        return "".join(part.text or "" for part in self.parts if part.type == "text")

    @property
    def place(self) -> tuple[str, int]:
        """Where the screen before this one ends; ``screen(before=...)`` takes it."""
        return self.node.id, self.parts[0].idx if self.parts else 0


class Item(NamedTuple):
    space: str
    key: str
    value: Any                    # nothing when it was removed
    changed: int


class Changes(NamedTuple):
    """What a stamp has not seen, as it is now."""

    nodes: list[Node]
    items: list[Item]
    stamp: int                    # ask from here the next time


@dataclass(frozen=True, slots=True)
class NewPart:
    """A part that takes the place of an imported one, see ``Write.correct``."""

    type: str
    text: str | None = None
    ref: int | None = None
    attrs: dict[str, Any] | None = None


class Operation(NamedTuple):
    """One thing the owner asked for, by its idempotency key."""

    key: str
    kind: str
    state: str                    # prepared, done, undone or purged
    nodes: list[int]
    facts: dict[str, Any]
    stamp: int
    new: bool                     # whether this write began it


__all__ = ["Changes", "File", "Item", "Message", "NewPart", "Node", "Operation", "Part", "Row"]
