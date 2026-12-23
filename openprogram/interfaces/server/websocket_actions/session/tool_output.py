"""Inline tool-output truncation for the wire, and the full-output fetch."""
from __future__ import annotations

import json

from openprogram.state.store.session.conversation_work import run_for_conversation
from openprogram.state.store.session.reading.parts import call_id_of


# Keep ordinary tool results byte-for-byte compatible while preventing one
# abnormal result from dominating the session_loaded JSON frame. The full
# persisted node remains available through get_full_tool_output.
TOOL_OUTPUT_INLINE_MAX_BYTES = 32 * 1024


def _serialized_string_prefix(text: str, limit: int = TOOL_OUTPUT_INLINE_MAX_BYTES) -> str:
    """Longest leading substring whose JSON string stays within ``limit``."""
    # Every character is at least one byte of the JSON string.
    low, high = 0, min(len(text), limit)
    while low < high:
        middle = (low + high + 1) // 2
        size = len(json.dumps(
            text[:middle], ensure_ascii=False,
        ).encode("utf-8"))
        if size <= limit:
            low = middle
        else:
            high = middle - 1
    return text[:low]


# What the call tree under a reply draws; arguments and blocks stay in the store.
CALL_ROW_FIELDS = ("id", "role", "function", "content", "status", "is_error", "duration_ms", "caller")


# One reply's whole call tree on the wire. It leaves room in the initial
# history page (128 KiB) for the reply itself and the turns around it.
CALL_TREE_MAX_BYTES = 96 * 1024


def _serialized_size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))


def call_tree_rows(rows: list[dict]) -> list[dict]:
    """One reply's call tree, given depth-first, within ``CALL_TREE_MAX_BYTES``.

    The tree's shape is paid for first. Only a tree too wide to describe at all
    loses rows, from the end of the walk, so every kept row keeps its ancestors.
    Bodies then fill what is left in the same order, each under the inline cap,
    and rows reached after the budget is spent carry an empty body.
    """
    kept: list[tuple[dict, dict]] = []
    spent = _serialized_size([])
    for row in rows:
        shape = {field: row[field] for field in CALL_ROW_FIELDS if field in row}
        if call_id := call_id_of(row):
            # What pairs a call's tree with its block (``transcript/children.py``).
            shape["tool_call_id"] = call_id
        if "content" in shape:
            shape["content"] = ""
        cost = _serialized_size(shape) + len(", ")
        if spent + cost > CALL_TREE_MAX_BYTES:
            break
        spent += cost
        kept.append((row, shape))
    empty_body = _serialized_size("")
    for row, shape in kept:
        content = row.get("content")
        if "content" not in shape:
            continue
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)
        limit = min(TOOL_OUTPUT_INLINE_MAX_BYTES, CALL_TREE_MAX_BYTES - spent + empty_body)
        size = _serialized_size(text)
        if size <= limit:
            shape["content"] = content
        else:
            text = _serialized_string_prefix(text, limit)
            shape["content"] = text
            size = _serialized_size(text)
        spent += size - empty_body
    return [shape for _, shape in kept]


# The most bytes one character takes in a JSON string: a control character
# written as ``\u00XX``.
_JSON_CHAR_MAX_BYTES = 6


def _truncate_tool_record(
    record: dict,
    *,
    message_id: str,
    fallback_node_id: str | None = None,
    seen: dict | None = None,
) -> dict:
    """``record`` with a result over the wire cap cut to it; ``record`` itself otherwise.

    ``seen`` holds what one pass over a turn already decided. A reply's
    calls come twice (its calls and its blocks), so the same result comes by again as the same
    object or as an equal string.
    """
    result = record.get("result")
    if isinstance(result, str) and len(result) * _JSON_CHAR_MAX_BYTES + 2 <= TOOL_OUTPUT_INLINE_MAX_BYTES:
        return record
    node_id = record.get("tool_call_id") or fallback_node_id
    by_record = (id(record), message_id, node_id)
    if seen is not None and by_record in seen:
        return seen[by_record][1]
    truncated = _bounded_record(record, result, message_id, node_id, seen)
    if seen is not None:
        seen[by_record] = (record, truncated)  # holds the record, so its id stays its own
    return truncated


def bounded_block(block: dict, message_id: str) -> dict:
    """A reply's block within the wire cap; the block itself when it is within, or no tool's."""
    return _truncate_tool_record(block, message_id=message_id) if block.get("type") == "tool" else block


def _bounded_record(record: dict, result, message_id: str, node_id, seen: dict | None) -> dict:
    cut = seen.get(result) if seen is not None and isinstance(result, str) else None
    if cut is None:
        serialized = json.dumps(
            result, ensure_ascii=False, default=str,
        ).encode("utf-8")
        if len(serialized) <= TOOL_OUTPUT_INLINE_MAX_BYTES:
            cut = (len(serialized), None)
        else:
            text = result if isinstance(result, str) else serialized.decode("utf-8")
            cut = (len(serialized), _serialized_string_prefix(text))
        if seen is not None and isinstance(result, str):
            seen[result] = cut
    total, prefix = cut
    if prefix is None or not node_id:
        return record
    return {
        **record,
        "result": prefix,
        "truncated": True,
        "total_bytes": total,
        "message_id": message_id,
        "node_id": node_id,
    }


def _truncate_tool_blocks(
    blocks: list,
    *,
    message_id: str,
    tool_node_ids: list[str],
    seen: dict | None = None,
) -> tuple[list, bool]:
    changed = False
    tool_index = 0
    output = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "tool":
            output.append(block)
            continue
        fallback = (
            tool_node_ids[tool_index] if tool_index < len(tool_node_ids) else None
        )
        tool_index += 1
        truncated = _truncate_tool_record(
            block, message_id=message_id, fallback_node_id=fallback, seen=seen,
        )
        changed = changed or truncated is not block
        output.append(truncated)
    return output, changed


def _truncate_tool_outputs_for_wire(messages: list[dict]) -> list[dict]:
    """Copy only messages whose inline tool result crosses the wire cap."""
    output = []
    seen: dict = {}
    for message in messages:
        message_id = str(message.get("id") or "")
        tool_calls = message.get("tool_calls")
        tool_node_ids = [
            str(call.get("tool_call_id"))
            for call in (tool_calls or [])
            if isinstance(call, dict) and call.get("tool_call_id")
        ]
        changed = False
        copied = message
        if isinstance(tool_calls, list):
            truncated_calls = [
                _truncate_tool_record(call, message_id=message_id, seen=seen)
                if isinstance(call, dict) else call
                for call in tool_calls
            ]
            if any(a is not b for a, b in zip(truncated_calls, tool_calls)):
                copied = {**copied, "tool_calls": truncated_calls}
                changed = True

        blocks = message.get("blocks")
        if isinstance(blocks, list):
            truncated_blocks, blocks_changed = _truncate_tool_blocks(
                blocks, message_id=message_id, tool_node_ids=tool_node_ids, seen=seen,
            )
            if blocks_changed:
                copied = {**copied, "blocks": truncated_blocks}
                changed = True

        output.append(copied if changed else message)
    return output


# All tool results of one turn on the wire: about half of what one live update
# may carry (``publisher.MAX_UPDATE_BYTES``), so a long turn that ends still
# goes out as an update.
TURN_RESULTS_MAX_BYTES = 256 * 1024
# What stays of a result past it, enough for the one line its closed card shows.
TURN_RESULT_PREFIX_BYTES = 256


def _fetchable_calls(stored: list[dict]) -> set[tuple[str, str]]:
    """``(reply id, call id)`` of every call whose row ``get_full_tool_output`` finds."""
    calls: set[tuple[str, str]] = set()
    for row in stored:
        caller, row_id = row.get("caller"), row.get("id")
        if row.get("role") != "tool" or not caller or not row_id:
            continue
        calls.add((caller, row_id))
        calls.add((caller, row_id.removeprefix(f"{caller}_t_")))
        if call_id := call_id_of(row):
            calls.add((caller, call_id))
    return calls


def limit_turn_results(rows: list[dict], stored: list[dict]) -> None:
    """Keep the tool results of one projected turn within ``TURN_RESULTS_MAX_BYTES``.

    The newest calls keep their results, being the ones next to the answer.
    Past the limit a result is cut to a prefix with the same markers as a
    single large one, and its card reads the rest when it is opened. A result
    the store has no row for, or whose card reads it as data, stays whole.
    """
    from openprogram.interfaces.server.transcript.blocks import AGENTIC_TOOL_NAMES

    calls = [
        (row, block) for row in rows for block in row.get("blocks") or []
        if block.get("type") == "tool" and isinstance(block.get("result"), str)
    ]
    if sum(len(block["result"]) for _, block in calls) * _JSON_CHAR_MAX_BYTES <= TURN_RESULTS_MAX_BYTES:
        return
    spent = 0
    fetchable: set[tuple[str, str]] | None = None
    cut: dict[int, dict] = {}
    for row, block in reversed(calls):
        size = _serialized_size(block["result"])
        if spent + size <= TURN_RESULTS_MAX_BYTES or size <= TURN_RESULT_PREFIX_BYTES:
            spent += size
            continue
        # Older results are cut from here on, also those that would still fit.
        spent = TURN_RESULTS_MAX_BYTES
        # A provider's search lists its sources from the result, in the closed row.
        if block.get("mcp_app") or block.get("provider_executed") or block.get("tool") in AGENTIC_TOOL_NAMES:
            continue
        message_id, node_id = block.get("message_id") or row["id"], block.get("node_id") or block.get("tool_call_id")
        if fetchable is None:
            fetchable = _fetchable_calls(stored)
        if (message_id, node_id) not in fetchable:
            continue
        block.update(
            result=_serialized_string_prefix(block["result"], TURN_RESULT_PREFIX_BYTES), truncated=True,
            total_bytes=block.get("total_bytes") or size, message_id=message_id, node_id=node_id,
        )
        cut[id(block)] = block
    if not cut:
        return
    for row in rows:
        # ``tools`` names the same calls in the same order (``blocks.project_blocks``).
        tools = iter(row.get("tools") or [])
        for block in row.get("blocks") or []:
            if block.get("type") != "tool" or block.get("tool") in AGENTIC_TOOL_NAMES:
                continue
            tool = next(tools, None)
            if tool is not None and id(block) in cut:
                tool.update(truncated=True, totalBytes=block["total_bytes"],
                            messageId=block["message_id"], nodeId=block["node_id"])


# The most of a saved whole output one request returns; a longer one says
# where the rest is.
FULL_OUTPUT_MAX_CHARS = 1_000_000


def _whole_output(row: dict):
    """A tool row's whole output: the file a bounded result saved
    (``details.output.full_path``, ``tool_dispatch._as_stored``), which
    holds the tool's own text without the note written for the model, or
    the row's text when it has none or the file is gone."""
    details = row.get("details") if isinstance(row.get("details"), dict) else {}
    output = details.get("output") if isinstance(details.get("output"), dict) else {}
    path = output.get("full_path")
    if isinstance(path, str) and path:
        try:
            with open(path, encoding="utf-8", errors="replace") as stream:
                text = stream.read(FULL_OUTPUT_MAX_CHARS + 1)
        except OSError:
            text = None
        if text is not None:
            if len(text) > FULL_OUTPUT_MAX_CHARS:
                text = (text[:FULL_OUTPUT_MAX_CHARS]
                        + f"\n[... the rest is in {path} ...]")
            return text
    return row.get("content", "")


def _call_row(db, session_id: str, message_id: str, name: str) -> dict | None:
    """The row of the call a block of reply ``message_id`` names. Reads what this one call holds."""
    # An ordinary tool's row is named after the provider's call id and its reply.
    for row in db.get_messages_by_id(session_id, [name, f"{message_id}_t_{name}"]):
        if row.get("role") == "tool" and row.get("caller") == message_id:
            return row
    # A Program's row has an id of its own.
    called = (row["id"] for row in db.transcript_children(session_id, message_id, texts=False)
              if row.get("role") == "tool" and call_id_of(row) == name)
    return next(iter(db.get_messages_by_id(session_id, list(called)[:1])), None)


async def handle_get_full_tool_output(ws, cmd: dict) -> None:
    """Return one persisted tool node's untruncated output."""
    from openprogram.runtime.context.session_database import default_db

    session_id = cmd.get("session_id")
    message_id = cmd.get("message_id")
    node_id = cmd.get("node_id")
    request_id = cmd.get("request_id")
    data = {
        "session_id": session_id,
        "message_id": message_id,
        "node_id": node_id,
        "request_id": request_id,
    }
    row = None
    if all(isinstance(value, str) and value for value in (
        session_id, message_id, node_id,
    )):
        # The rows are read under the conversation's lock: off the loop.
        row = await run_for_conversation(session_id, _call_row, default_db(), session_id, message_id, node_id)
    if row is None:
        data["error"] = "tool output not found"
    else:
        data["result"] = _whole_output(row)
    await ws.send_text(json.dumps({
        "type": "full_tool_output",
        "data": data,
    }, ensure_ascii=False, default=str))
