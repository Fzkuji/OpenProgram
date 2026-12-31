"""The wire shapes of a transcript read; TypeScript is generated from these."""
from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict, Union

from openprogram.state.messages.call_state import CallReason, CallState

RowKind = Literal[
    "user", "assistant", "function_run", "system_text", "system_event", "compaction_card",
    "agent_notice", "received_message", "spawned_root", "sub_agent_step", "external_reference", "silent",
]
RowStatus = Literal["pending", "running", "streaming", "paused", "cancelling", "done", "error", "cancelled", "interrupted"]
RowOrigin = Literal["person", "agent_delivery"]
AudioTranscriptionStatus = Literal[
    "pending", "transcribing", "completed", "silent", "failed", "cancelled", "blocked_by_privacy", "skipped",
]


class AudioTranscription(TypedDict, total=False):
    status: AudioTranscriptionStatus
    text: str
    language: str
    engine: str
    model: str
    errorCode: str | None
    errorMessage: str | None
    service: str
    progress: float | None
    chunkIndex: int | None
    chunkTotal: int | None
    updatedAt: float | None


class AudioAttachment(TypedDict, total=False):
    attachmentId: str
    sha256: str
    path: str
    filename: str
    mimeType: str
    sizeBytes: int
    durationMs: int | None
    kind: str
    origin: str
    trustLevel: str
    transcription: AudioTranscription


class Block(TypedDict, total=False):
    id: str
    index: int
    type: str
    text: str
    tool: str
    tool_call_id: str
    input: str
    result: str
    is_error: bool
    outcome: str
    # Of a tool block: the state of the call, why it waits or did not run where that is
    # known, and what the person who declined it wrote (``state/messages/call_state.py``).
    state: CallState
    reason: CallReason
    note: str
    truncated: bool
    total_bytes: int
    # A result the agent loop bounded: how long the tool's whole output is
    # (``total_lines``, ``total_chars``) and how much the card shows
    # (``shown_chars``); "view full output" reads the saved file.
    full_output: dict[str, int]
    message_id: str
    node_id: str
    provider_executed: bool
    citations: list[Any]
    timestamp: float
    # The task and the step a text, thinking or tool block belongs to
    # (``state/messages/task_blocks.py``); absent when it belongs to none.
    task: str
    step: str
    # A tool call's MCP App view (``extensions/mcp/apps.py``): the server and
    # tool it belongs to, its HTML, declared content policy and the call's
    # raw MCP result. The Web chat draws it in the call's card.
    mcp_app: dict[str, Any]


class Row(TypedDict, total=False):
    """The existing ChatMsg, built on the server, plus what the projection decides."""

    id: str
    role: Literal["user", "assistant", "system"]
    rowKind: RowKind
    content: str
    status: RowStatus
    timestamp: float
    blocks: list[Block]
    kind: Literal["compaction", "snip", "event", "unreadable"]
    slot: Literal["card", "event"]
    coveredBy: str
    origin: RowOrigin
    clientRequestId: str
    steeringReplyId: str
    continuedBy: str
    continues: list[str]
    blockId: str | None
    attachCards: list[Row]
    runtimeChildren: list[Row]
    callRoots: list[dict[str, Any]]
    audioAttachments: list[AudioAttachment]
    # Only in the answer to ``since`` (``transcript/resume.py``): the client has
    # the row, which comes with what the rows around it say of it; or it has the
    # begin of the reply, and ``blocks``, ``tools`` and the texts are what follows.
    same: bool
    kept: Kept


class _ListedCall(TypedDict, total=False):
    toolIndex: int
    tool: dict[str, Any]


class ChangedCall(_ListedCall):
    """A call among the blocks a client keeps, as it is now, with its entry of ``tools``."""

    index: int
    block: Block


class _Texts(TypedDict, total=False):
    """Lengths in UTF-16 units: of the text of one block, and of the reply's ``content`` and ``thinking``."""

    text: int
    content: int
    thinking: int


class Kept(_Texts):
    """How much of a reply a client keeps; ``text`` is of the first block that is sent."""

    blocks: int
    tools: int
    changed: list[ChangedCall]


class HeldReply(_Texts):
    """How much a client has of a reply that was still written; ``last`` is the id of its last block, ``text`` of that."""

    blocks: int
    last: str


class Since(TypedDict):
    """Where a client that comes back stands: the ``since`` of a ``load_session``."""

    stamp: str
    # The first and the last turn it holds.
    first: str
    last: str
    replies: dict[str, HeldReply]


class Turn(TypedDict):
    id: str
    rows: list[Row]


class Window(TypedDict):
    """The span a read returned, counted in turns of the branch."""

    head_id: str | None
    revision: int
    # Which record, and up to which change of it: a client that comes back sends the last one it got.
    stamp: str
    before: str | None
    after: str | None
    start: int
    end: int
    total: int
    # The answer to ``since``: the turns before ``start`` are as the client has them. A read without it says nothing of them.
    joins: NotRequired[bool]


class TurnUpsert(TypedDict):
    kind: Literal["turn_upsert"]
    turn: Turn
    afterTurnId: str | None


class RowUpsert(TypedDict):
    kind: Literal["row_upsert"]
    turnId: str
    afterRowId: str | None
    row: Row


ItemUpsert = TypedDict("ItemUpsert", {
    "kind": Literal["item_upsert"],
    "turnId": str,
    "rowId": str,
    "list": Literal["blocks", "tools", "attachCards", "runtimeChildren", "callRoots"],
    "item": dict[str, Any],
    "index": NotRequired[int],
})


class RowPatch(TypedDict):
    kind: Literal["row_patch"]
    turnId: str
    rowId: str
    fields: dict[str, Any]


class WindowStale(TypedDict):
    kind: Literal["window_stale"]
    head_id: str | None
    reason: Literal["branch", "structure"]


TranscriptChange = Union[TurnUpsert, RowUpsert, ItemUpsert, RowPatch, WindowStale]


class TranscriptUpdate(TypedDict):
    """A numbered change to one view; ``previous`` is the revision it applies on."""

    session_id: str
    view: str
    previous: int
    revision: int
    stamp: str
    changes: list[TranscriptChange]
