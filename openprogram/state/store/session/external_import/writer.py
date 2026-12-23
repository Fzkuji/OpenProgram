"""Write parsed turns into a session as the DAG a native turn produces.

Per turn: a user node chained after the previous reply (``caller=ROOT``),
one llm reply node holding the reply text plus the ordered ``blocks`` /
``tool_calls`` the chat renders, and one code node per tool call hanging
off the reply (``caller=<reply id>``). Ids are derived from the source,
so writing the same turn twice is a no-op.

Every node is stamped ``imported_from`` — the chat uses it to label the
conversation, and the context renderer uses it to replay the other
agent's tool calls as text, since those tools do not exist here.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Optional

from openprogram.state.store.session import session_node_writer
from openprogram.state.store.session.nodes import Call, ROLE_CODE, ROLE_LLM, ROLE_USER

from .model import ExternalSession, ToolBlock, Turn

_ROOT_ID = "ROOT"
_UNSAFE_ID = re.compile(r"[^A-Za-z0-9_.-]")


def node_prefix(agent: str, source_id: str) -> str:
    digest = hashlib.sha1(f"{agent}:{source_id}".encode("utf-8")).hexdigest()[:10]
    return f"imp{digest}"


def user_id(prefix: str, index: int) -> str:
    return f"{prefix}_{index:04d}"


def reply_id(prefix: str, index: int) -> str:
    return f"{user_id(prefix, index)}_reply"


def _tool_node_id(reply: str, call_id: str, taken: set[str]) -> str:
    base = f"{reply}_t_{_UNSAFE_ID.sub('_', call_id)[:80]}"
    node_id, n = base, 1
    while node_id in taken:
        n += 1
        node_id = f"{base}_{n}"
    taken.add(node_id)
    return node_id


def _input_text(arguments: Any) -> str:
    return json.dumps(arguments, ensure_ascii=False, default=str)


def _blocks(turn: Turn) -> tuple[list[dict], list[dict]]:
    """The reply's ordered ``blocks`` and slim ``tool_calls`` lists."""
    blocks: list[dict] = []
    calls: list[dict] = []
    for block in turn.blocks:
        if isinstance(block, ToolBlock):
            call = {
                "tool": block.name,
                "tool_call_id": block.call_id,
                "input": _input_text(block.arguments),
                "result": block.result,
                "is_error": block.is_error,
            }
            blocks.append({"type": "tool", **call})
            calls.append({"id": block.call_id, **call})
        else:
            blocks.append(dict(block))
    return blocks, calls


def with_pictures(store, session_id: str, turn: Turn, text: Optional[str] = None) -> tuple[str, list[dict]]:
    """``text`` (``turn``'s own by default) with each picture's placeholder made an
    attachment marker of its bytes, kept in the conversation's ``media/`` as a picture
    sent here is, and the message's ``metadata.media`` (so a turn here sends the
    pictures again). A picture with no placeholder of its own follows the one before
    it; one whose bytes the transcript lacks, or that cannot be kept, stays as it was."""
    text = turn.user_text if text is None else text
    if not any(data for data, _mime, _place in turn.images):
        return text, []
    from pathlib import Path
    from openprogram.state.messages.attachment_markers import format_marker
    from openprogram.state.store.session.files import media as _media
    try:
        session_dir = store._session_dir(session_id)  # noqa: SLF001 - the conversation's own folder
    except Exception:  # noqa: BLE001
        return text, []
    kept: list[dict] = []
    cursor = 0  # where the picture before ended in ``text``
    for data, mime, place in turn.images:
        at = text.find(place, cursor) if place else -1
        record = _media.save(session_dir, data, mime) if data else None
        size = None
        if record is not None:
            try:
                size = Path(record["path"]).stat().st_size
            except OSError:
                record = None
        if record is None:
            cursor = at + len(place) if at >= 0 else cursor
            continue
        kept.append(record)
        name = f"image-{len(kept)}{_media.kept_path(record, session_dir).suffix}"
        marker = format_marker(name, record["path"], size or 0, mime)
        if at >= 0:
            text = text[:at] + marker + text[at + len(place):]
            cursor = at + len(marker)
        else:
            before = "\n\n" if cursor else ""
            after = "\n\n" if not cursor and text else ""
            text = text[:cursor] + before + marker + after + text[cursor:]
            cursor += len(before) + len(marker)
    # The model reads the text first, then the pictures (as a turn sent here does).
    first = 1 if text.strip() else 0
    return text, [{**record, "index": first + n} for n, record in enumerate(kept)]


def _nodes(store, session_id: str) -> dict[str, Call]:
    """The conversation's nodes as they are here now, by id, to look at and not to change."""
    read_index = getattr(store, "read_index", None)
    return (read_index(session_id, lambda index: index.nodes_by_id) if read_index else None) or {}


def _stands(there: Optional[Call], node: Call) -> bool:
    """``there`` already says what ``node`` does."""
    if there is None or (there.output, there.name, there.input) != (node.output, node.name, node.input):
        return False
    kept = there.metadata if isinstance(there.metadata, dict) else {}
    return all(key in kept and kept[key] == value for key, value in (node.metadata or {}).items())


class _NewNodes:
    """The nodes not here yet, written many at a time (``SessionNodeWriter.append_many``).

    A node that is here is changed only after the new ones before it are written, so
    the log has them in the order of the transcript."""

    def __init__(self, store, session_id: str) -> None:
        self._store = store
        self._session_id = session_id
        self._writer = session_node_writer.SessionNodeWriter(store, session_id, advance_head=False)
        self._nodes: list[Call] = []

    def append(self, node: Call) -> None:
        self._nodes.append(node)
        if len(self._nodes) >= session_node_writer.BATCH_NODES:
            self.flush()

    def flush(self) -> None:
        nodes, self._nodes = self._nodes, []
        for node in self._writer.append_many(nodes):  # written elsewhere since this pass looked
            _refresh(self._store, self._session_id, node)


def _refresh(store, session_id: str, node: Call) -> None:
    store.update_node(session_id, node.id, output=node.output, name=node.name,
                      input=node.input, metadata=node.metadata)


def _put(store, writer: _NewNodes, session_id: str, node: Call, there: Optional[Call]) -> None:
    """Append ``node``, or refresh it when an earlier import wrote it. ``there`` is the node as
    it is here: of a long turn read as it grows, all calls but the last stand as they were."""
    if _stands(there, node):
        return
    if there is not None and store.message_exists(session_id, node.id):
        writer.flush()
        _refresh(store, session_id, node)
    else:
        writer.append(node)


def _reply_stream_change(
    old_output: Any,
    old_blocks: list,
    new_output: Any,
    new_blocks: list,
) -> dict[str, Any]:
    """Minimal ``node.stream`` change advancing ``old_output``/``old_blocks`` to the new values."""
    change: dict[str, Any] = {}
    common = 0
    limit = min(len(old_blocks), len(new_blocks))
    while common < limit and old_blocks[common] == new_blocks[common]:
        common += 1

    if common == len(old_blocks) - 1 >= 0 and len(new_blocks) >= len(old_blocks):
        old_tail = old_blocks[common]
        new_tail = new_blocks[common]
        if (
            isinstance(old_tail, dict)
            and isinstance(new_tail, dict)
            and old_tail.get("type") in ("text", "thinking")
            and old_tail.get("type") == new_tail.get("type")
            and {k: v for k, v in old_tail.items() if k != "text"}
            == {k: v for k, v in new_tail.items() if k != "text"}
        ):
            old_text = old_tail.get("text")
            new_text = new_tail.get("text")
            if old_text is None:
                old_text = ""
            if new_text is None:
                new_text = ""
            if isinstance(old_text, str) and isinstance(new_text, str) and new_text.startswith(old_text):
                if len(new_text) > len(old_text):
                    change["text"] = [common, new_text[len(old_text):]]
                common = len(old_blocks)

    if common < max(len(old_blocks), len(new_blocks)):
        change["from"] = common
        change["blocks"] = new_blocks[common:]

    if isinstance(old_output, str) and isinstance(new_output, str) and new_output.startswith(old_output):
        if len(new_output) > len(old_output):
            change["output_tail"] = new_output[len(old_output):]
    elif new_output != old_output:
        change["output"] = new_output

    return change


def _extra_blocks(extra: Any) -> Optional[list]:
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except (TypeError, ValueError):
            return None
    if isinstance(extra, dict) and isinstance(extra.get("blocks"), list):
        return extra["blocks"]
    return None


@dataclass
class _Reply:
    """A reply still being answered, as it was last written: its ``blocks``, the JSON of
    each and of each call, and the ``extra`` they make."""
    blocks: list[dict]
    block_parts: list[str]
    call_parts: list[str]
    extra: str


#: The replies being answered in their apps now, by conversation and node. One that runs for
#: hours holds megabytes of calls that stand as they were; only what is added is made JSON.
_REPLIES = 4
_replies: OrderedDict[tuple[str, str], _Reply] = OrderedDict()


def _reply(last: Optional[_Reply], blocks: list[dict], calls: list[dict]) -> _Reply:
    """The reply of ``blocks`` and ``calls``, taking from ``last`` what stands."""
    stands = 0
    if last is not None:
        for old, new in zip(last.blocks, blocks):
            if old != new:
                break
            stands += 1
    tools = sum(block.get("type") == "tool" for block in blocks[:stands])
    block_parts = (last.block_parts[:stands] if last else []) + [_input_text(b) for b in blocks[stands:]]
    call_parts = (last.call_parts[:tools] if last else []) + [_input_text(c) for c in calls[tools:]]
    extra = f'{{"tool_calls": [{", ".join(call_parts)}], "blocks": [{", ".join(block_parts)}]}}'
    return _Reply(blocks, block_parts, call_parts, extra)


def _put_reply(
    store,
    writer: _NewNodes,
    session_id: str,
    node: Call,
    blocks: list[dict],
    there: Optional[Call],
    *,
    running: bool,
    last: Optional[_Reply] = None,
) -> None:
    """Append a reply node, or stream only what grew since the last sync (``last``).
    ``there``: the reply as it is here."""
    if there is None:
        writer.append(node)
        return

    if blocks and hasattr(store, "get_node") and hasattr(store, "update_stream_progress"):
        existing = store.get_node(session_id, node.id)
        if existing is not None and existing.name == node.name:
            old_meta = existing.metadata if isinstance(existing.metadata, dict) else {}
            new_meta = node.metadata if isinstance(node.metadata, dict) else {}
            closing = old_meta.get("status") == "running" and new_meta.get("status") != "running"
            written = old_meta.get("extra")
            old_blocks = last.blocks if last is not None and last.extra == written else _extra_blocks(written)
            if not closing and old_blocks is not None:
                meta_diff = {
                    key: value for key, value in new_meta.items()
                    if key != "extra" and (key not in old_meta or old_meta[key] != value)
                }
                can_stream = (running and not meta_diff) or (
                    not running
                    and old_meta.get("status") == new_meta.get("status")
                    and len(blocks) >= 16
                    and len(blocks) >= len(old_blocks)
                    and blocks[:len(old_blocks)] == old_blocks
                    and set(meta_diff).issubset({"completed_at"})
                )
                if can_stream:
                    change = _reply_stream_change(existing.output, old_blocks, node.output, blocks)
                    if meta_diff:
                        change["metadata"] = meta_diff
                    if not change:
                        return
                    writer.flush()
                    store.update_stream_progress(
                        session_id,
                        node.id,
                        change=change,
                        quiet=False,
                        output=node.output,
                        name=node.name,
                        metadata=node.metadata,
                    )
                    return

    _put(store, writer, session_id, node, there)


def write_turns(
    store,
    session_id: str,
    session: ExternalSession,
    *,
    start: int = 0,
    predecessor: str = _ROOT_ID,
    indices: Optional[list[int]] = None,
    offset: int = 0,
    open_turn: Optional[int] = None,
) -> Optional[str]:
    """Write ``session.turns[start:]`` (or the turns at ``indices``, in
    order, each after the one before); return the last reply's id.

    A turn's nodes are numbered by its index plus ``offset``: after an
    earlier reading counted turns this one does not, new turns are numbered
    past what was written then.

    Turns already in the session are refreshed in place (same ids), so
    a turn that was still running when first imported gets completed.
    The turn at ``open_turn`` is still being answered in its app: its reply
    is written running, and so is each call that has no result yet.
    """
    from .tool_names import name_tools

    name_tools(session)  # each call as OpenProgram's own tool, where it has one
    writer = _NewNodes(store, session_id)
    if not store.message_exists(session_id, _ROOT_ID):
        writer.append(Call(id=_ROOT_ID, created_at=session.started_at or time.time(),
                           role=ROLE_USER, output="", metadata={"display": "root"}))
    nodes = _nodes(store, session_id)
    stamp = {"agent": session.agent, "source_id": session.source_id}
    prefix = node_prefix(session.agent, session.source_id)
    last: Optional[str] = None
    previous = predecessor
    for index in (indices if indices is not None else range(start, len(session.turns))):
        turn = session.turns[index]
        started = turn.timestamp or time.time()
        uid, rid = user_id(prefix, index + offset), reply_id(prefix, index + offset)
        shown, media = with_pictures(store, session_id, turn)
        _put(store, writer, session_id, Call(
            id=uid, created_at=started, role=ROLE_USER, output=shown,
            caller=_ROOT_ID, predecessor=previous,
            metadata={"source": "import", "imported_from": stamp,
                      "import_fingerprint": turn.fingerprint(), **({"media": media} if media else {})},
        ), nodes.get(uid))
        blocks, calls = _blocks(turn)
        running = index == open_turn
        reply_meta: dict[str, Any] = {
            "status": "running" if running else "completed" if turn.blocks else "cancelled",
            "source": "import",
            "imported_from": stamp,
            "started_at": started,
            "completed_at": None if running else turn.ended_at or started,
        }
        if turn.model:
            reply_meta["model"] = reply_meta["token_model"] = turn.model
        written = _replies.pop((session_id, rid), None)
        if blocks:
            reply = _reply(written, blocks, calls)
            reply_meta["extra"] = reply.extra
            if running:
                _replies[(session_id, rid)] = reply
                while len(_replies) > _REPLIES:
                    _replies.popitem(last=False)
        _put_reply(
            store,
            writer,
            session_id,
            Call(
                id=rid,
                created_at=started,
                role=ROLE_LLM,
                name=turn.model,
                output=turn.reply_text(),
                predecessor=uid,
                metadata=reply_meta,
            ),
            blocks,
            nodes.get(rid),
            running=running,
            last=written,
        )
        taken: set[str] = set()
        for tool in turn.tools():
            node_id = _tool_node_id(rid, tool.call_id, taken)
            _put(store, writer, session_id, Call(
                id=node_id,
                created_at=tool.timestamp or started, role=ROLE_CODE,
                name=tool.name, input=tool.arguments, output=tool.result,
                caller=rid,
                metadata={"tool_call_id": tool.call_id, "is_error": tool.is_error,
                          "imported_from": stamp,
                          "status": "running" if running and tool.result is None else "completed"},
            ), nodes.get(node_id))
        previous = last = rid
    writer.flush()
    return last
