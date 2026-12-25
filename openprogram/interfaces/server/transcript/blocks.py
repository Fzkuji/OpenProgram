"""A reply's blocks as a read shows them: stored order, with ids."""
from __future__ import annotations

from typing import Any

from openprogram.state.messages.call_state import state_of_block

from .legacy import normalize_citations

AGENTIC_TOOL_NAMES = {"gui_agent"}


def js_string(value: Any) -> str:
    """``String(value)`` as the web client would have written it."""
    if isinstance(value, str):
        return value
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return ",".join("" if item is None else js_string(item) for item in value)
    if value is None:
        return ""
    return "[object Object]"


def _tool_status(block: dict) -> str:
    outcome = block.get("outcome")
    if outcome == "cancelled":
        return "cancelled"
    if outcome in ("not_started", "unknown") or block.get("is_error"):
        return "error"
    # A call the stream opened and no result has come back to: it is still running.
    # The chat reads this only while its reply is live (assistant-bubble.tsx).
    if block.get("result") is None and outcome is None and block.get("provider_executed") is not True:
        return "running"
    return "done"


def _result(block: dict) -> str | None:
    result = block.get("result")
    return None if result is None else js_string(result)


def _known(fields: dict) -> dict:
    """A long turn repeats these keys thousands of times; an empty one is not sent."""
    return {key: value for key, value in fields.items() if value is not None}


def _owned(block: dict) -> dict:
    """The task and step a block belongs to (``state/messages/task_blocks.py``)."""
    return {key: block[key] for key in ("task", "step") if isinstance(block.get(key), str) and block[key]}


def _state(block: dict) -> dict:
    """The state of a call as the record's reader put it on the block; read from the block where there is no record of it."""
    found = block if "state" in block else state_of_block(block)
    return {key: found[key] for key in ("state", "reason", "note") if key in found}


def project_block(row_id: str, index: int, block: Any) -> tuple[dict | None, dict | None]:
    """One stored block as the wire carries it, and its entry of ``tools`` when it is a call that has one.

    Empty text and thinking are not drawn. A tool block whose store names no call keeps a generated call id.
    """
    if not isinstance(block, dict):
        return None, None
    kind = block.get("type")
    if kind == "thinking" and block.get("text"):
        return {"index": index, "type": "thinking", "text": block["text"], **_owned(block)}, None
    if kind == "text" and block.get("text"):
        citations = normalize_citations(block.get("citations"))
        return {"index": index, "type": "text", "text": block["text"],
                **({"citations": citations} if citations else {}), **_owned(block)}, None
    if kind == "steering" and block.get("message_id"):
        return {"index": index, "type": "steering", "message_id": block["message_id"],
                "text": block.get("text"), "timestamp": block.get("timestamp")}, None
    if kind != "tool":
        return None, None
    call_id = block.get("tool_call_id") or f"{row_id}_t{index}"
    tool = block.get("tool") or "?"
    full_output = block.get("full_output") if isinstance(block.get("full_output"), dict) else None
    drawn: dict = _known({
        "index": index, "type": "tool", "tool": tool, "tool_call_id": call_id,
        "input": block.get("input") or "", "result": _result(block),
        "truncated": block.get("truncated") is True, "total_bytes": block.get("total_bytes"),
        "full_output": full_output,
        # A bounded result's card reads its whole output by these.
        "message_id": block.get("message_id") or (row_id if full_output else None),
        "node_id": block.get("node_id") or (call_id if full_output else None),
        "is_error": bool(block.get("is_error")), "outcome": block.get("outcome"),
        **_state(block), **_owned(block),
    })
    if not block.get("tool_call_id"):
        drawn["id"] = f"tool:{index}"
    if block.get("provider_executed") is True:
        drawn["provider_executed"] = True
    if isinstance(block.get("mcp_app"), dict):
        # The call's MCP App view (extensions/mcp/apps.py), drawn in its card.
        drawn["mcp_app"] = block["mcp_app"]
    if tool in AGENTIC_TOOL_NAMES:
        return drawn, None
    # The body travels once, on the block; the client copies it back (turn-rows.ts).
    return drawn, _known({
        "id": call_id, "tool": tool,
        "truncated": block.get("truncated") is True, "totalBytes": block.get("total_bytes"),
        "messageId": block.get("message_id"), "nodeId": block.get("node_id"),
        "isError": bool(block.get("is_error")),
        **({"providerExecuted": True} if block.get("provider_executed") is True else {}),
        "status": _tool_status(block),
    })


def project_blocks(row_id: str, stored: list) -> tuple[list[dict], list[dict], str | None]:
    """``(blocks, tools, thinking)`` for one reply. ``index`` stays the stored position (``project_block``)."""
    blocks: list[dict] = []
    tools: list[dict] = []
    thinking: str | None = None
    for index, block in enumerate(stored):
        drawn, tool = project_block(row_id, index, block)
        if drawn is not None:
            blocks.append(drawn)
            if drawn["type"] == "thinking":
                thinking = (thinking or "") + drawn["text"]
        if tool is not None:
            tools.append(tool)
    return blocks, tools, thinking


class BlockIds:
    """Gives the blocks of a reply their stable ids, one after another.

    Text and thinking count runs of their type, so a run the final write
    splits keeps its first id and an open step keeps its place.
    """

    def __init__(self) -> None:
        self._runs: dict[str, int] = {}
        self._seen: dict[str, int] = {}
        self._in_run: dict | None = None

    def _unique(self, value: str) -> str:
        count = self._seen.get(value, 0)
        self._seen[value] = count + 1
        return f"{value}#{count}" if count else value

    def name(self, block: dict) -> None:
        kind = block.get("type")
        if kind == "tool" and block.get("id"):
            self._in_run = None  # a stored tool block that named no call
        elif kind == "tool" and block.get("tool_call_id"):
            self._in_run = None
            block["id"] = self._unique(block["tool_call_id"])
        elif kind == "steering" and block.get("message_id"):
            self._in_run = None
            block["id"] = self._unique(f"steering:{block['message_id']}")
        elif self._in_run is not None and self._in_run["type"] == kind and kind in ("text", "thinking"):
            self._in_run["parts"] += 1
            block["id"] = f"{self._in_run['id']}.{self._in_run['parts']}"
        else:
            number = self._runs.get(kind, 0)
            self._runs[kind] = number + 1
            self._in_run = {"type": kind, "id": f"{kind}:{number}", "parts": 0}
            block["id"] = self._in_run["id"]


def assign_block_ids(blocks: list[dict]) -> None:
    ids = BlockIds()
    for block in blocks:
        ids.name(block)
