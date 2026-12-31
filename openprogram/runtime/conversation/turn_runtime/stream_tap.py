"""Event-stream tap — incremental tool-node persistence (dispatcher-split).

Wraps the caller's ``on_event`` so tool_execution_end envelopes are
sniffed and each completed tool row is written to the DB incrementally —
without changing ``_run_loop_blocking``'s signature (test mocks wrap it
positionally and would break on a new kwarg).
"""
from __future__ import annotations

import json
import logging
import time
import weakref
from typing import TYPE_CHECKING, Callable, Mapping
from dataclasses import dataclass

from openprogram.runtime.conversation.event_parsing import STORED_DETAILS_KEY, STORED_MEDIA_KEY, STORED_RESULT_KEY
from openprogram.runtime.conversation.turn_runtime.call_records import record_call
from openprogram.state.messages.provider_markers import has_provider_markers
from openprogram.state.messages.reply_text import opening_separator, reply_text
from openprogram.state.messages import task_blocks
from openprogram.state.messages.attachment_markers import markers_as_names

if TYPE_CHECKING:
    from openprogram.runtime.conversation.turn_runtime.types import EventCallback
    from openprogram.runtime.agent.turns.request import TurnRequest

_log = logging.getLogger(__name__)


def _needs_rescan(text: str) -> bool:
    """Whether ``text`` may contain attachment or provider markers that bypass raw delta append."""
    return "[" in text or has_provider_markers(text)


def utf16_length(text: str) -> int:
    """Length in UTF-16 units, the unit a browser's string offsets use."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _is_drawn_block(block: dict) -> bool:
    """Whether ``project_block`` (interfaces/server/transcript/blocks.py) draws this block.

    Empty ``thinking``/``text`` blocks (e.g. OpenAI Responses encrypted
    reasoning with an empty summary) stay in the record for prompt-cache
    replay, but are omitted from the projected block array sent to clients.
    """
    kind = block.get("type")
    if kind == "tool":
        return True
    if kind == "steering":
        return "message_id" not in block or bool(block.get("message_id"))
    if kind in ("text", "thinking"):
        return "text" not in block or bool(block.get("text"))
    return False


def _drawn_indices(blocks: list[dict]) -> list[int]:
    """Drawn array index of each entry in ``blocks`` (matching ``project_blocks``)."""
    drawn = 0
    out: list[int] = []
    for block in blocks:
        out.append(drawn)
        if _is_drawn_block(block):
            drawn += 1
    return out


def block_item_id(blocks: list[dict], index: int) -> str:
    """The stable id of a text or thinking block.

    ``<type>:<n>`` counts runs of that type among drawn blocks (matching
    ``BlockIds`` in ``interfaces/server/transcript/blocks.py``); a later block
    in the same run is ``<type>:<n>.<k>``, so a block the tap merged keeps its
    id when the final write segments it.
    """
    kind = blocks[index].get("type")
    run = -1
    position = 0
    prev_kind: str | None = None
    for i in range(index + 1):
        if i < index and not _is_drawn_block(blocks[i]):
            continue
        cur = blocks[i].get("type")
        if cur == kind:
            if prev_kind != kind:
                run += 1
                position = 0
            else:
                position += 1
        prev_kind = cur
    return f"{kind}:{run}.{position}" if position else f"{kind}:{run}"


def naming_reply_row(on_event: "EventCallback", session_id: str, user_msg_id: str, reply_row_id: str) -> "EventCallback":
    """Stamp the reply's row id on every frame of this turn that lacks one.

    A client looks up the reply a result, error or retry frame answers by
    this ``row_id``; it never builds the id from ``msg_id`` itself.
    """
    def emit(env: dict) -> None:
        data = env.get("data") if env.get("type") == "chat_response" else None
        if (isinstance(data, dict) and "row_id" not in data and data.get("msg_id") == user_msg_id
                and data.get("session_id") in (None, session_id)
                and data.get("type") not in ("user_message", "audio_transcription_updated")):
            env = {**env, "data": {**data, "row_id": reply_row_id}}
        on_event(env)
    return emit


#: The taps of the replies streamed in this process now, by conversation and reply.
_streaming: "weakref.WeakValueDictionary[tuple[str, str], StreamTap]" = weakref.WeakValueDictionary()


def is_streamed_here(session_id: str, reply_id: str) -> bool:
    """Whether a turn of this process sends the text of this reply as it arrives."""
    return (session_id, reply_id) in _streaming


@dataclass(eq=False)
class StreamTap:
    callback: Callable[[dict], None]
    flush: Callable[[], None]
    blocks: list[dict]
    # What the reply belonged to before its first task call
    # (``state.messages.task_blocks``): ``{"task", "step"}`` or None.
    initial: dict | None = None
    # For a turn that records its steps itself (``production_driver.safe_points``):
    # the blocks of a response that ended, what ended a call, and that the
    # call is on record now. ``end_block``: nothing more joins the open text.
    settle: Callable[[list[dict]], list[dict]] | None = None
    take_end: Callable[[str], dict | None] | None = None
    call_recorded: Callable[[str], None] | None = None
    end_block: Callable[[], None] | None = None
    #: The turn goes on from the responses this reply has.
    go_on: Callable[[], None] | None = None
    #: How many blocks belong to responses that ended; -1 while the turn records none.
    settled: Callable[[], int] = lambda: -1

    def __call__(self, env: dict) -> None:
        self.callback(env)


def final_blocks(tap: StreamTap, ordered: list[dict], cancel_event) -> list[dict]:
    """The blocks a reply's terminal write keeps.

    A turn that records each response as it ends keeps what it recorded, and
    of a response that a Stop cut the text that was shown, marked ``partial``:
    it is sent on unsigned, its reasoning not at all (``context.session_dag.render``).

    Of any other, the loop's ordered blocks win: on a Stop they hold every response that
    ended, signed as it was, and the cut one's text marked ``partial``
    (``turn_tally._keep_stopped_response``). The tap's trace stands in
    when they hold nothing. Either way each block is stamped with the task
    and step it belongs to, from the task calls the tap saw
    (``state.messages.task_blocks``).
    """
    settled = tap.settled()
    if settled >= 0:
        cut = [block for block in tap.blocks[settled:] if block.get("type") != "tool" or block.get("result") is not None]
        if cancel_event is not None and cancel_event.is_set():
            cut = [{**block, "partial": True} if block.get("type") in ("text", "thinking") else block for block in cut]
        return [*tap.blocks[:settled], *cut]
    chosen = ordered or tap.blocks
    task_blocks.stamp(chosen, task_blocks.effects_of(tap.blocks), tap.initial)
    return chosen


def _starting_owner(req: "TurnRequest") -> dict | None:
    """The task a reply continues from its first block (the ``reply_task_owner``
    turn moment: the open task of the Goal this turn works for)."""
    if getattr(req, "goal_verification", None):
        return None
    try:
        from openprogram.runtime.conversation import turn_hooks
        for task_owner in turn_hooks.handlers("reply_task_owner"):
            owner = task_owner(req)
            if owner is not None:
                return owner
        return None
    except Exception:
        _log.debug("task of the turn not read for session %s", req.session_id, exc_info=True)
        return None


def make_stream_tap(
    *,
    on_event: "EventCallback",
    req: "TurnRequest",
    assistant_msg_id: str,
    placeholder_inserted: bool,
    agentic_tool_names: "Mapping[str, str]",
) -> StreamTap:
    """Return the wrapped ``on_event`` used for the agent-loop run.

    ``agentic_tool_names`` names the turn's Programs with the ``expose`` of
    each; the loop runner fills it once it has resolved the tool list. A
    Program writes the node of its call itself, so the tap adds the model's
    side to it instead of writing a second one (``call_records``).

    Every ``stream_event`` frame of this reply gets a ``seq`` one higher
    than the last, and the persisted row records the ``stream_seq`` its
    content already reflects. A client that loads the row mid-turn applies
    only frames with a higher ``seq``, so no delta is shown twice or lost.
    """
    _tool_args_by_id: dict[str, dict] = {}
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store import SessionNodeWriter
    store = default_db()
    writer = SessionNodeWriter(store, req.session_id)
    # A resumed execution reuses its placeholder and its earlier display trace.
    node = store.get_node(req.session_id, assistant_msg_id)
    existing = (node.metadata or {}) if node else {}
    extra = existing.get("extra") or {}
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except (ValueError, TypeError):
            extra = {}
    if not isinstance(extra, dict):
        extra = {}
    blocks: list[dict] = [dict(b) for b in extra.get("blocks", [])]
    # A resumed execution keeps what its reply started with; a new one asks.
    if "task_initial" not in extra and not blocks:
        started_with = _starting_owner(req)
        if started_with:
            extra["task_initial"] = started_with
    initial: dict | None = task_blocks.clean_effect(extra.get("task_initial"))
    if initial is not None and not initial.get("task"):
        initial = None
    # What the next block belongs to: ``{"task", "step"}`` or empty.
    owner: dict = task_blocks.owner_after(blocks, initial)
    # The task whose segment for this reply starts with its first real call.
    segment_due: list = [initial["task"]] if initial else []
    for block in blocks:
        if block.get("type") == "tool" and block.get("tool_call_id"):
            _tool_args_by_id[block["tool_call_id"]] = block
    # A resumed execution continues its reply's numbering.
    stream_seq = int(extra.get("stream_seq") or 0) if isinstance(extra, dict) else 0
    dirty = False
    # The blocks before this one belong to responses that ended.
    settled = -1
    # The last text block has ended: the next text is another block.
    block_ended = False
    # Calls of a response that ended, whose card stands before the call starts.
    not_begun: set[str] = set()
    # What ended a call, until the turn records it in one step with what it needs itself.
    ends: dict[str, dict] = {}

    from openprogram.state.memory.policy import stamp as _memory_stamp

    def _tail() -> tuple[int, int]:
        """Where the blocks end now: their count and the open text block's length."""
        last = blocks[-1] if blocks else None
        open_text = last is not None and last.get("type") in ("text", "thinking")
        return len(blocks), len(last["text"]) if open_text else 0

    # Where the provider response now streaming began. A response that is
    # sent again (a ``retry`` frame with ``restart``) is cut back to here.
    response_start = _tail()

    # What the record already holds of this reply, so each later write records
    # only what was added (``record_nodes.grow_node``): the first
    # write is the whole trace, then the open block's new text, or the
    # blocks from the first one that changed. Rewriting the whole trace on
    # every delta made a long reply's log grow with the square of its size.
    persisted: dict = {"written": False, "count": 0, "tail": None, "output": "", "changed_from": None,
                       "split": None}
    block_utf16_lens: list[int] = [utf16_length(b.get("text") or "") for b in blocks]
    block_item_ids: list[str] = [block_item_id(blocks, i) for i in range(len(blocks))]
    block_drawn_indices: list[int] = _drawn_indices(blocks)
    open_has_bracket: list[bool] = [_needs_rescan(b.get("text") or "") for b in blocks]
    extra_dirty_chars = 0
    fast_append_delta: str | None = None

    def _sync_block_caches_on_append() -> None:
        blk = blocks[-1]
        text = blk.get("text") or ""
        block_utf16_lens.append(utf16_length(text) if text else 0)
        block_item_ids.append(block_item_id(blocks, len(blocks) - 1))
        next_drawn = (block_drawn_indices[-1] + (1 if _is_drawn_block(blocks[-2]) else 0)) if len(blocks) > 1 else 0
        block_drawn_indices.append(next_drawn)
        open_has_bracket.append(_needs_rescan(text))

    def _changed(index: int) -> None:
        """Block ``index`` changed other than by text added to the open block."""
        current = persisted["changed_from"]
        persisted["changed_from"] = index if current is None else min(current, index)

    def _remember(output: str) -> None:
        last = blocks[-1] if blocks else None
        persisted.update(
            written=True, count=len(blocks), output=output, changed_from=None,
            tail=len(last["text"]) if last is not None and last.get("type") in ("text", "thinking") else None,
        )

    def _stored(block: dict) -> dict:
        """A copy: the store keeps it, and the block here goes on changing."""
        if block.get("type") == "tool" and block.get("tool_call_id") in ends:
            # Its end is recorded whole, with the call's node, in a moment.
            return {key: value for key, value in block.items() if key not in ("result", "is_error", "outcome")}
        return dict(block)

    def _stream_change(output: str) -> dict:
        count, previous = len(blocks), persisted["count"]
        start = min(count, previous, *(() if persisted["changed_from"] is None else (persisted["changed_from"],)))
        change: dict = {"stream_seq": stream_seq}
        tail = previous - 1
        if persisted["split"] == tail and count > previous and start > tail >= 0:
            # The block that just closed reached the log as pieces; write it
            # whole once, so a search of the log finds its text on one line
            # even when the reply never gets its closing whole write.
            start = tail
        if persisted["split"] is not None and start <= persisted["split"]:
            persisted["split"] = None
        if start > tail >= 0 and persisted["tail"] is not None:
            text = blocks[tail].get("text") or ""
            if len(text) > persisted["tail"]:
                change["text"] = [tail, text[persisted["tail"]:]]
                persisted["split"] = tail
        if start < max(count, previous):
            change["from"] = start
            change["blocks"] = [_stored(block) for block in blocks[start:]]
        if output.startswith(persisted["output"]):
            if len(output) > len(persisted["output"]):
                change["output_tail"] = output[len(persisted["output"]):]
        else:
            change["output"] = output
        return change

    def _drop_restarted_response() -> bool:
        count, length = response_start
        changed = len(blocks) > count
        del blocks[count:]
        del block_utf16_lens[count:]
        del block_item_ids[count:]
        del block_drawn_indices[count:]
        del open_has_bracket[count:]
        if count and blocks[count - 1].get("type") in ("text", "thinking"):
            text = blocks[count - 1]["text"]
            if len(text) > length:
                truncated = text[:length]
                blocks[count - 1]["text"] = truncated
                block_utf16_lens[count - 1] = utf16_length(truncated)
                open_has_bracket[count - 1] = _needs_rescan(truncated)
                changed = True
        if changed:
            _changed(max(count - 1, 0))
        owner.clear()
        owner.update(task_blocks.owner_after(blocks, initial))
        return changed

    def _start_segment(tool: str | None) -> None:
        """The first real call of a reply that continues a task begins the
        reply's segment of it."""
        if not segment_due or tool in task_blocks.TASK_TOOLS or owner.get("task") != segment_due[0]:
            return
        task_id = segment_due.pop()
        try:
            from openprogram.runtime.conversation import turn_hooks
            for open_segment in turn_hooks.handlers("reply_segment"):
                open_segment(req, assistant_msg_id, task_id)
        except Exception:
            _log.debug("task segment not started for session %s", req.session_id, exc_info=True)

    def _apply_effect(index: int, effect) -> None:
        """A task call returned: it and every block after it change owner."""
        effect = task_blocks.clean_effect(effect)
        if effect is None:
            return
        blocks[index]["task_effect"] = effect
        first = task_blocks.stamp(blocks, task_blocks.effects_of(blocks), initial)
        if first is not None:
            _changed(first)
        owner.clear()
        owner.update(task_blocks.owner_after(blocks, initial))
        if segment_due and effect.get("task") == segment_due[0]:
            # The call wrote the segment itself.
            segment_due.clear()

    def flush(*, quiet: bool = False) -> None:
        nonlocal dirty, extra_dirty_chars, fast_append_delta
        if not dirty or not placeholder_inserted:
            return
        try:
            # A marker the model wrote is not a file the turn attached
            # (those are added at the end, send_file.with_attachments);
            # a reply cut off here (a worker restart) keeps this text.
            if fast_append_delta is not None and persisted["written"]:
                output = persisted["output"] + fast_append_delta
            else:
                output = markers_as_names(reply_text(blocks))
            fast_append_delta = None
            if persisted["written"]:
                change = _stream_change(output)
                if len(change) > 1:     # a frame of something the record has already is no write of its own
                    store.update_stream_progress(
                        req.session_id, assistant_msg_id, change=change, quiet=quiet,
                        output=output, metadata=_memory_stamp(req))
            else:
                fields = {
                    "output": output,
                    "metadata": {
                        **_memory_stamp(req),
                        "extra": json.dumps({
                            **extra,
                            "blocks": [_stored(block) for block in blocks], "stream_seq": stream_seq,
                        }, default=str),
                    },
                }
                if quiet:
                    store.update_stream_progress(req.session_id, assistant_msg_id, **fields)
                else:
                    writer.update(assistant_msg_id, **fields)
            _remember(output)
            dirty = False
        except Exception:
            fast_append_delta = None
            _changed(max(len(blocks) - 1, 0))
            _log.warning("failed to persist chat progress for session %s", req.session_id, exc_info=True)

    def settle(given: list[dict]) -> list[dict]:
        """A response ended with these blocks. They take the place of what was streamed of it."""
        nonlocal settled, dirty, fast_append_delta, response_start, block_ended
        start = max(settled, 0)
        while start < len(blocks) and blocks[start].get("type") == "steering":
            start += 1
        cards = {block["tool_call_id"]: block for block in blocks[start:]
                 if block.get("type") == "tool" and block.get("tool_call_id")}
        # A search the provider ran has its card since it began.
        ended = [{**owner, **cards.get(block.get("tool_call_id"), {}), **{key: value for key, value in block.items() if value is not None}}
                 if block.get("type") == "tool" else {**block, **owner} for block in given]
        for block in ended:
            if block.get("type") == "tool" and not block.get("provider_executed"):
                block.setdefault("result", None)
                block.setdefault("is_error", False)
                not_begun.add(str(block["tool_call_id"]))
        del blocks[start:], block_utf16_lens[start:], block_item_ids[start:], block_drawn_indices[start:], open_has_bracket[start:]
        for block in ended:
            blocks.append(block)
            _sync_block_caches_on_append()
        settled, response_start = len(blocks), _tail()
        # The turn writes them with the end of the response.
        fast_append_delta, dirty, block_ended = None, False, True
        persisted.update(count=len(blocks), tail=None, changed_from=None, split=None, output=markers_as_names(reply_text(blocks)),
                         written=persisted["written"] or "task_initial" not in extra)
        return [dict(block) for block in ended]

    def go_on() -> None:
        nonlocal settled, block_ended
        settled, block_ended = len(blocks), True
        not_begun.update(str(block["tool_call_id"]) for block in blocks if block.get("type") == "tool"
                         and block.get("tool_call_id") and block.get("result") is None and not block.get("provider_executed"))

    def take_end(tool_call_id: str) -> dict | None:
        return ends.pop(tool_call_id, None)

    def call_recorded(tool_call_id: str) -> None:
        """Its result is on record; the card may say more, such as the view of an app."""
        ends.pop(tool_call_id, None)
        flush()

    def end_block() -> None:
        nonlocal block_ended
        block_ended = True

    def finish() -> None:
        """Nothing more comes: write what is left, also of a call whose end no step recorded."""
        for tool_call_id in list(ends):
            record_call(store, req, assistant_msg_id, tool_call_id, **ends.pop(tool_call_id))
        flush()

    def _owns(payload: dict) -> bool:
        # Runtime children share this callback but own different rows.
        if payload.get("session_id") not in (None, req.session_id):
            return False
        return payload.get("msg_id") in (
            None, req.user_msg_id, assistant_msg_id.removesuffix("_reply"),
            assistant_msg_id,
        )

    def _records_itself(evt: dict) -> bool:
        """Whether the turn records the end of this call as one of its steps. It does not of one that a Stop cut."""
        return settled >= 0 and bool(evt.get("tool_call_id")) and evt.get("outcome") != "cancelled" and not evt.get("provider_executed")

    def _end_of(evt: dict) -> dict:
        """What the record of a call needs of the event of its end (``record_call``)."""
        meta = _tool_args_by_id.get(evt["tool_call_id"], {})
        return {
            "name": meta.get("tool") or evt.get("tool") or "",
            "sent": meta.get("input") or {},
            # What the model read, so every later request sends
            # the same bytes; the frame's ``result`` is a preview.
            "result": str(evt.get(STORED_RESULT_KEY, evt.get("result")) or ""),
            "programs": agentic_tool_names,
            "is_error": bool(evt.get("is_error")),
            "outcome": evt.get("outcome"),
            "details": evt.get(STORED_DETAILS_KEY),
            "media": evt.get(STORED_MEDIA_KEY),
        }

    def _on_event_persist(env: dict) -> None:
        nonlocal dirty, stream_seq
        payload = env.get("data") if env.get("type") == "chat_response" else None
        evt = payload.get("event") if isinstance(payload, dict) else None
        if (isinstance(payload, dict) and payload.get("type") == "stream_event"
                and isinstance(evt, dict) and evt.get("type") == "tool_preparing"):
            # Ephemeral mid-generation progress never persists to SQLite or advances stream_seq.
            on_event(env)
            return
        if (isinstance(payload, dict) and payload.get("type") == "stream_event"
                and _owns(payload)):
            stream_seq += 1
            payload["seq"] = stream_seq
        # A frame sent before a read is reflected in that read, so the row
        # is written first. A failed write still emits; the offset shows it.
        _persist(env)
        if isinstance(payload, dict) and isinstance(payload.get("event"), dict):
            # The whole result is for the tool node; clients get the preview.
            payload["event"].pop(STORED_RESULT_KEY, None)
            payload["event"].pop(STORED_DETAILS_KEY, None)
            payload["event"].pop(STORED_MEDIA_KEY, None)
        on_event(env)

    def _persist(env: dict) -> None:
        nonlocal dirty, response_start, extra_dirty_chars, fast_append_delta, settled, block_ended
        if not placeholder_inserted:
            return
        try:
            if env.get("type") != "chat_response":
                return
            payload = env.get("data") or {}
            if (payload.get("type") == "user_message" and payload.get("steering")
                    and payload.get("assistant_msg_id") == assistant_msg_id
                    and payload.get("session_id") == req.session_id):
                if not any(b.get("type") == "steering" and b.get("message_id") == payload.get("msg_id") for b in blocks):
                    blocks.append({"type":"steering", "message_id":payload["msg_id"],
                                   "text":payload.get("content", ""), "timestamp":payload.get("timestamp")})
                    _sync_block_caches_on_append()
                    response_start = _tail()
                    if settled >= 0:
                        settled = len(blocks)
                    dirty = True
                    flush()
                return
            if payload.get("type") != "stream_event" or not _owns(payload):
                return
            evt = payload.get("event") or {}
            etype = evt.get("type")
            if etype == "retry":
                if evt.get("restart"):
                    # The request goes out again: the failed response's text
                    # and reasoning leave the row before the new ones arrive.
                    if _drop_restarted_response():
                        dirty = True
                        flush()
                elif evt.get("reason") not in ("transport", "network_wait"):
                    # A continuation: the response ended, the next one adds to it.
                    response_start = _tail()
                return
            if etype == "tool_view":
                # The MCP App view of a call still running: its card shows it
                # now, and its result joins it when the call ends.
                for index in range(len(blocks) - 1, -1, -1):
                    block = blocks[index]
                    if (block.get("type") == "tool" and block.get("tool_call_id") == evt.get("tool_call_id")
                            and block.get("result") is None and isinstance(evt.get("mcp_app"), dict)):
                        block["mcp_app"] = evt["mcp_app"]
                        _changed(index)
                        dirty = True
                        flush()
                        break
                return
            if etype in {"thinking", "text", "tool_use", "tool_result"}:
                fast_append_delta = None
                if etype in {"thinking", "text"}:
                    delta = evt.get("text") or ""
                    was_open = bool(blocks and blocks[-1].get("type") == etype and not block_ended and len(blocks) > settled)
                    block_ended = False
                    if was_open:
                        offset = block_utf16_lens[-1]
                    else:
                        offset = 0
                        blocks.append({"type": etype, "text": "", **owner})
                        _sync_block_caches_on_append()
                    if etype == "text" and delta and not blocks[-1]["text"]:
                        # The first text of a passage after a tool call,
                        # reasoning or a steering message: a client that
                        # builds the reply's flat text from deltas puts
                        # this before it (``reply_text.stream_text``).
                        separator = opening_separator(blocks, len(blocks) - 1, delta)
                        if separator:
                            evt["separator"] = separator
                    prev_text = blocks[-1]["text"]
                    blocks[-1]["text"] = prev_text + delta
                    if delta:
                        block_utf16_lens[-1] += utf16_length(delta)
                        if _needs_rescan(delta):
                            open_has_bracket[-1] = True
                        extra_dirty_chars += len(delta)
                    if persisted["written"] and persisted["changed_from"] is None and was_open and persisted["count"] == len(blocks):
                        if etype == "thinking":
                            fast_append_delta = fast_append_delta if fast_append_delta is not None else ""
                        elif prev_text and not open_has_bracket[-1]:
                            fast_append_delta = (fast_append_delta or "") + delta
                    payload.update(
                        row_id=assistant_msg_id,
                        item_id=block_item_ids[-1],
                        item_index=block_drawn_indices[-1],
                        offset=offset,
                        **{key: blocks[-1][key] for key in ("task", "step") if blocks[-1].get(key)},
                    )
                elif etype == "tool_use":
                    tid = evt.get("tool_call_id")
                    if tid in not_begun:
                        # Its card came with the end of the response.
                        not_begun.discard(tid)
                        if evt.get("task_effect") is not None:
                            index = max(at for at, b in enumerate(blocks) if b.get("type") == "tool" and b.get("tool_call_id") == tid)
                            _apply_effect(index, evt["task_effect"])
                        _start_segment(evt.get("tool"))
                    elif not tid or not any(b.get("type") == "tool" and b.get("tool_call_id") == tid for b in blocks):
                        card = {
                            "type": "tool", "tool": evt.get("tool"),
                            "tool_call_id": tid,
                            "input": evt.get("input"), "result": None,
                            "is_error": False, **owner,
                        }
                        if evt.get("provider_executed"):
                            card["provider_executed"] = True
                        blocks.append(card)
                        _sync_block_caches_on_append()
                        if evt.get("task_effect") is not None:
                            # Its ``task_progress`` moved the reply before it ran.
                            _apply_effect(len(blocks) - 1, evt["task_effect"])
                        _start_segment(evt.get("tool"))
                else:
                    for index in range(len(blocks) - 1, -1, -1):
                        block = blocks[index]
                        if (block.get("type") == "tool"
                                and block.get("tool_call_id") == evt.get("tool_call_id")):
                            if not _records_itself(evt) or any(
                                    key in evt for key in (STORED_RESULT_KEY, "full_output", "mcp_app")):
                                _changed(index)     # else the call's node says all of it
                            block.update(result=evt.get("result"),
                                         is_error=bool(evt.get("is_error")),
                                         outcome=evt.get("outcome"))
                            if settled >= 0 and not evt.get("provider_executed"):
                                if evt.get("outcome") == "cancelled":
                                    block["outcome"] = "cancelled"
                                else:       # the call's node says it
                                    del block["outcome"]
                            if evt.get("full_output"):
                                block["full_output"] = evt["full_output"]
                            if isinstance(evt.get("mcp_app"), dict):
                                block["mcp_app"] = evt["mcp_app"]
                            if evt.get("provider_executed"):
                                # The query of a provider search is often
                                # known only when it ends.
                                block["provider_executed"] = True
                                if evt.get("input"):
                                    block["input"] = evt.get("input")
                            stored_details = evt.get(STORED_DETAILS_KEY)
                            if isinstance(stored_details, dict) and "task" in stored_details:
                                _apply_effect(index, stored_details["task"])
                            break
                    else:
                        if evt.get("provider_executed"):
                            blocks.append({
                                "type": "tool", "tool": evt.get("tool"),
                                "tool_call_id": evt.get("tool_call_id"),
                                "provider_executed": True,
                                "input": evt.get("input"),
                                "result": evt.get("result"),
                                "is_error": bool(evt.get("is_error")),
                                "outcome": evt.get("outcome"), **owner,
                            })
                            _sync_block_caches_on_append()
                if etype in {"tool_use", "tool_result"} and not evt.get("provider_executed"):
                    # Local tools run after a response ended; the next one starts here.
                    response_start = _tail()
                dirty = True
                if etype == "tool_result" and _records_itself(evt):
                    ends[evt["tool_call_id"]] = _end_of(evt)
                    return
                flush(quiet=etype in {"thinking", "text"})
            if etype == "text_end" and evt.get("citations"):
                for index in range(len(blocks) - 1, -1, -1):
                    if blocks[index].get("type") == "text":
                        blocks[index]["citations"] = list(evt["citations"])
                        _changed(index)
                        payload.update(row_id=assistant_msg_id, item_id=block_item_ids[index])
                        dirty = True
                        flush()
                        break
                return
            if evt.get("provider_executed"):
                # The provider ran this search; the reply's blocks carry it
                # and no local tool node (a ToolCall on replay) is written.
                return
            if etype == "tool_use":
                tid = evt.get("tool_call_id")
                if tid:
                    _tool_args_by_id[tid] = {
                        "tool": evt.get("tool"),
                        "input": evt.get("input"),
                    }
            elif etype == "tool_result":
                tid = evt.get("tool_call_id")
                if not tid:
                    return
                record_call(store, req, assistant_msg_id, tid, **_end_of(evt))
        except Exception:
            # Event-tap boundary: this runs inside the provider's stream
            # callback, so raising here would abort a turn that is
            # otherwise fine. A dropped tool node costs history fidelity,
            # which is worth a log line.
            _log.warning(
                "failed to persist tool node for session %s",
                req.session_id, exc_info=True,
            )

    tap = _streaming[req.session_id, assistant_msg_id] = StreamTap(
        _on_event_persist, finish, blocks, initial, settle=settle, take_end=take_end,
        call_recorded=call_recorded, end_block=end_block, go_on=go_on, settled=lambda: settled)
    return tap
