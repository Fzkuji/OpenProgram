"""Message-dict ⇄ Call-node translation helpers.

The message dict is the boundary shape the dispatcher, channels and
webui speak; ``Call`` is the on-disk DAG node. These pure functions
are the one place that converts between them:

  * ``openprogram/state/store/session/session_store.py`` — SessionStore's
    public surface takes and returns message dicts, and translates
    here on the way in and out.
  * ``openprogram/runtime/conversation/turn_runtime/`` — the placeholder-update path
    converts a small message-shape patch back into Call fields.

No I/O — just shape conversion. Keep stateless.
"""
from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from openprogram.state.store.session.unread import UNREAD, UnreadDict
from openprogram.state.store.session.nodes import MODEL_CALL, Call, ROLE_USER, ROLE_LLM, ROLE_CODE, call_as_read
from openprogram.state.store.session.reading.parts import call_states_of, extra_of


_USER_NATIVE = {"id", "role", "content", "timestamp"}
_ASSISTANT_NATIVE = {"id", "role", "content", "timestamp", "token_model", "call_states"}
_TOOL_NATIVE = {"id", "role", "content", "timestamp", "function", "extra"}


def _spread_extra(meta: dict) -> None:
    """A message appended whole keeps what its ``extra`` holds as fields of its own."""
    held = extra_of(meta)
    meta.pop("extra", None)
    for key, value in held.items():
        meta.setdefault(key, value)


def _msg_to_node(msg: dict) -> Call:
    role = msg.get("role", "user")
    base_id = msg.get("id") or uuid.uuid4().hex[:12]
    # Conversation-chain predecessor (聊天顺序上的前驱).
    predecessor = msg.get("predecessor")
    created_at = msg.get("timestamp") or time.time()

    if role == "user":
        meta = {k: v for k, v in msg.items() if k not in _USER_NATIVE}
        _spread_extra(meta)
        # The conv edge lives ONLY on the top-level field.
        meta.pop("predecessor", None)
        return Call(
            id=base_id,
            created_at=created_at,
            role=ROLE_USER,
            output=msg.get("content") or "",
            predecessor=predecessor or None,
            metadata=meta,
        )
    if role == "tool":
        extra = extra_of(msg)
        tool_use = extra.get("tool_use") or {}
        meta = {k: v for k, v in msg.items() if k not in _TOOL_NATIVE}
        leftover_extra = {k: v for k, v in extra.items() if k != "tool_use"}
        if leftover_extra:
            meta["extra"] = leftover_extra
        # Code/tool node: caller = the LLM (or ROOT) that invoked it.
        caller = tool_use.get("caller") or msg.get("caller") or predecessor or ""
        meta.pop("caller", None)
        meta.pop("predecessor", None)
        # Discriminator: a model-emitted tool_use code node carries a
        # tool_call_id (so the renderer can round-trip it as a real
        # ToolCall/ToolResult pair). Direct Agent method code nodes
        # have none and render as a user/assistant text pair. The id IS
        # the tool_call_id (base_id == "{assistant}_t_{tid}" or the tid),
        # surfaced explicitly here so render.py needn't parse the id.
        meta["tool_call_id"] = tool_use.get("tool_call_id") or base_id
        return Call(
            id=base_id,
            created_at=created_at,
            role=ROLE_CODE,
            name=tool_use.get("name") or msg.get("function") or "",
            input=tool_use.get("arguments") or {},
            output=msg.get("content"),
            caller=caller,
            metadata=meta,
        )
    meta = {k: v for k, v in msg.items() if k not in _ASSISTANT_NATIVE}
    _spread_extra(meta)
    if role == "system":
        meta["role"] = "system"
    # Conv predecessor lives ONLY on the top-level Call field.
    # Call.caller is reserved for sub-call semantics — only
    # attach-pointer rows (side-children of a user turn) set it, so
    # list_branches' "has caller → skip" filter correctly hides them
    # without hiding normal assistant nodes.
    _meta_pred = meta.pop("predecessor", None)
    conv_pred = predecessor or _meta_pred or ""
    is_attach = meta.get("function") == "attach"
    # Attach-pointer rows are side-children: their caller points at the
    # user turn that spawned them, so list_branches' "has caller → skip"
    # filter hides them. Normal assistant replies have no caller.
    return Call(
        id=base_id,
        created_at=created_at,
        role=ROLE_LLM,
        name=msg.get("token_model") or "",
        output=msg.get("content") or "",
        caller=(msg.get("caller") or conv_pred) if is_attach else (msg.get("caller") or ""),
        predecessor=conv_pred or None,
        metadata=meta,
    )


def _node_to_msg(node: Call, session_id: str) -> dict:
    meta = dict(node.metadata or {})

    # streaming-resume schema (docs/design/runtime/streaming-resume.md)
    # Every msg dict carries a ``status`` so the chat can tell at a
    # glance whether the producer is still running. Legacy nodes
    # without an explicit status default to ``done`` (they were
    # written by the pre-streaming-resume code path which only
    # persisted finished messages).
    meta.setdefault("status", "done")

    # Conv-chain predecessor: the top-level Call field is the only
    # source. Popped from meta so base.update(meta) can't override
    # the wire value with a stray copy.
    meta.pop("predecessor", None)
    conv_pred = node.predecessor or ""

    if node.is_user():
        base = {
            "id": node.id,
            "session_id": session_id,
            "role": "user",
            "content": node.output or "",
            # predecessor comes from metadata (set below via base.update);
            # caller is the sub-call edge (empty for plain user turns).
            "predecessor": conv_pred,
            "caller": node.caller or "",
            "timestamp": node.created_at,
        }
        base.update(meta)
        return base

    if node.is_code():
        # tool_call_id lives inside the tool_use blob (symmetric with
        # _msg_to_node, which reads it from there). pop from meta so it
        # doesn't leak as a stray top-level field via base.update(meta).
        _tcid = meta.pop("tool_call_id", None)
        called_as, arguments, result = node.name, node.input, node.output
        if meta.pop(MODEL_CALL, None) is not None:
            # A Program a model called. The row is the call as the model
            # made it and read it; what the Program returned is on its node.
            called_as, arguments, result = call_as_read(node) or (node.name, node.input, "")
        _tu = {
            "name": called_as,
            "arguments": arguments or {},
            "caller": node.caller or "",
        }
        if _tcid:
            _tu["tool_call_id"] = _tcid
        extra_blob = {"tool_use": _tu}
        if isinstance(meta.get("extra"), dict):
            extra_blob.update(meta.pop("extra"))
        # ``ensure_ascii=False`` so Chinese / non-ASCII characters in
        # tool output render naturally in chat instead of as ``\uXXXX``
        # escape sequences. Same for ``extra`` (which carries the
        # call's input args, often containing user-typed text).
        content = (
            json.dumps(result, ensure_ascii=False, default=str)
            if not isinstance(result, str) else result
        )
        base = {
            "id": node.id,
            "session_id": session_id,
            "role": "tool",
            "content": content,
            "predecessor": conv_pred,
            "caller": node.caller or "",
            "timestamp": node.created_at,
            "function": called_as,
            "extra": json.dumps(extra_blob, ensure_ascii=False, default=str),
        }
        base.update(meta)
        return base

    if node.is_llm():
        legacy_role = meta.pop("role", None) or "assistant"
        base = {
            "id": node.id,
            "session_id": session_id,
            "role": legacy_role,
            "content": node.output or "",
            "predecessor": conv_pred,
            "caller": node.caller or "",
            "timestamp": node.created_at,
            "token_model": node.name,
        }
        base.update(meta)
        if any(states := call_states_of(node)):
            base["call_states"] = states
        # Restore caller AFTER meta merge so attach-pointer rows keep
        # their pointer tag for the websocket_actions/session/load.py splicer.
        if node.caller:
            base["caller"] = node.caller
        return base

    return {
        "id": node.id,
        "session_id": session_id,
        "role": node.role or "unknown",
        "content": str(node.output or ""),
        "predecessor": conv_pred,
        "caller": node.caller or "",
        "timestamp": node.created_at,
    }


#: Metadata that is no field of the row, and what a tool row has inside ``extra``.
_EDGES = frozenset({"predecessor"})
_IN_TOOL_USE = _EDGES | {"extra", MODEL_CALL, "tool_call_id"}


class _RowTexts:
    """Makes the texts of one outline row from its node when they are asked for."""

    __slots__ = ("node", "session_id", "_row")

    def __init__(self, node: Call, session_id: str):
        self.node = node
        self.session_id = session_id
        self._row: dict | None = None

    def value(self, key: str) -> Any:
        if self._row is None:
            self._row = _node_to_msg(self.node, self.session_id)
        return self._row.get(key)

    def extra_names_caller(self) -> bool:
        """Whether ``extra`` may name another caller than the node does."""
        return "extra" in (self.node.metadata or {})


def _summary_to_msg(node: Call, session_id: str) -> dict:
    """``_node_to_msg`` of a summary; which messages it stands for is read when somebody asks."""
    metadata = node.metadata
    if not isinstance(metadata, UnreadDict) or not metadata.unread("covers_ids"):
        return _node_to_msg(node, session_id)
    known = replace(node, metadata={key: metadata[key] for key in metadata if key != "covers_ids"})
    return UnreadDict({**_node_to_msg(known, session_id), "covers_ids": UNREAD}, metadata.source, metadata.prefix)


def _node_to_outline(node: Call, session_id: str, *, askable: bool = True) -> dict:
    """``_node_to_msg``'s row for a reader that needs the shape of the
    conversation: every field is there, but ``content``, ``extra`` and the
    large metadata are made on first access. Building it reads no log.

    ``function`` of a Program a model called is the Program's own name here;
    the name the model used is in ``extra`` (``tool_use``). Not ``askable``, the
    row is a plain dict with ``UNREAD`` for each text: quicker to look at."""
    metadata = node.metadata or {}
    row = {
        "id": node.id, "session_id": session_id, "role": node.role or "unknown", "content": UNREAD,
        "predecessor": node.predecessor or "", "caller": node.caller or "", "timestamp": node.created_at,
    }
    if node.is_code():
        row.update(role="tool", function=node.name, extra=UNREAD)
    elif node.is_llm():
        row.update(role="assistant", token_model=node.name)
    elif not node.is_user():
        return _node_to_msg(node, session_id)
    kept_apart = _IN_TOOL_USE if node.is_code() else _EDGES
    if type(metadata) is dict and kept_apart.isdisjoint(metadata):
        row.update(metadata)
    else:
        row.update([(key, value) for key, value in dict.items(metadata) if key not in kept_apart])
    row.setdefault("status", "done")
    if node.is_llm():
        row["role"] = metadata.get("role") or "assistant"
        if node.caller:
            row["caller"] = node.caller
    return UnreadDict(row, _RowTexts(node, session_id)) if askable else row


#: Marks that make a call more than one of its reply's calls.
_OWN_ROW = frozenset({
    "covers_ids", "display", "execution_control", "extra", "function", "kind", "role", "source", "structural",
    "type",
})


@dataclass(frozen=True, slots=True)
class TranscriptOutline:
    """The shape of a conversation, with its texts left in the log."""

    #: ``_node_to_outline`` of every conversation node but the plain calls. The
    #: texts of a plain prompt or reply cannot be asked for here (``askable``).
    rows: list[dict]
    #: Reply id → the ids of its plain calls: tool calls that nothing else hangs
    #: from by its conversation edge or by a message, and that carry no mark. They
    #: are nine tenths of a long conversation and each is only drawn in its reply.
    calls: dict[str, list[str]]
    #: Node id → its number, which says its place in the store's order.
    order: dict[str, int]


#: Marks of a message whose text a view asks for: a summary's is on its card,
#: an attach row's may hold what it attaches.
_TEXT_ASKED_FOR = frozenset({"covers_ids", "function", "attach", "kind"})


def outline(nodes: list[Call], in_conversation: Callable[[Call], bool], hidden: set[str],
            session_id: str) -> TranscriptOutline:
    """The outline of ``nodes``, the conversation's in store order.

    ``in_conversation(node)`` says which nodes are shown at all; for a plain
    call that is all but the ``hidden`` ones."""
    named = {node.predecessor for node in nodes}
    named.update(node.caller for node in nodes if node.role != ROLE_CODE)
    replies = {node.id for node in nodes if node.role == ROLE_LLM
               and (node.metadata or {}).get("role") in (None, "", "assistant") and in_conversation(node)}
    rows: list[dict] = []
    calls: dict[str, list[str]] = {}
    for node in nodes:
        if (node.role == ROLE_CODE and node.caller in replies and not node.predecessor and node.id not in named
                and _OWN_ROW.isdisjoint(node.metadata or ()) and not (node.name or "").startswith("context/")):
            if node.id not in hidden:
                calls.setdefault(node.caller, []).append(node.id)
        elif in_conversation(node):
            metadata = node.metadata or {}
            rows.append(_node_to_outline(node, session_id, askable=(
                node.role == ROLE_CODE or not _TEXT_ASKED_FOR.isdisjoint(metadata)
                or metadata.get("source") == "agent_spawn")))
    return TranscriptOutline(rows, calls, {node.id: node.seq for node in nodes})


def _row_to_session(row: dict) -> dict[str, Any]:
    extra = dict(row.get("extra") or {})
    out: dict[str, Any] = {
        "id": row["id"],
        "agent_id": row.get("agent_id") or "",
        "title": row.get("title") or "",
        "created_at": row.get("created_at") or 0,
        "updated_at": row.get("updated_at") or 0,
        "source": row.get("source") or None,
        "head_id": row.get("last_node_id"),
        "model": row.get("model") or None,
        "context_tree": None,
        "extra_meta": extra or None,
        "last_prompt_tokens": extra.get("last_prompt_tokens", 0),
    }
    for k, v in extra.items():
        out.setdefault(k, v)
    return out
