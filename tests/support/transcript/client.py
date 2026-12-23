"""What a browser holds of a conversation: a read, and every frame after it.

The same rules as the web client's reducer (``apply-transcript-update.ts``) and
its text frames, for tests that compare who watched with who reads now.
"""
from __future__ import annotations

import copy
from typing import Any

from tests.support.transcript.live_server import LiveChat


def _units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


class Client:
    """Follows the frames of a chat's timeline from its last read on."""

    def __init__(self, chat: LiveChat) -> None:
        self.chat = chat
        self.reads = 0
        self.read()

    def read(self) -> None:
        self.chat.wait_published()
        reply = next(frame["data"] for frame in self.chat.read() if frame["type"] == "session_loaded")
        self.chat._reply_delivered()
        self.turns: list[dict] = copy.deepcopy(reply["turns"])
        self.revision, self.stamp = reply["window"]["revision"], reply["window"]["stamp"]
        self.held: list[dict] = []
        self.stale: str | None = None
        self.reads += 1
        self.at = len(self.chat.timeline)

    def follow(self) -> None:
        """Take what was sent since; read again where a browser would."""
        self.chat.wait_published()
        frames, self.at = self.chat.timeline[self.at:], len(self.chat.timeline)
        for step in frames:
            frame = step.get("frame") or {}
            data = frame.get("data") or {}
            if frame.get("type") == "transcript_update":
                self._update(data)
            elif frame.get("type") == "chat_response" and data.get("type") == "stream_event" and "offset" in data:
                self._text(data)
        if self.stale:
            self.read()

    def come_back(self) -> dict:
        """The connection was lost after the last ``follow``: say where this client stands, and take what it missed.
        The answer; one with rows this client lacks is read again, as a browser would."""
        self.chat.wait_published()
        replies = {row["id"]: _held(row) for turn in self.turns for row in turn["rows"]
                   if row.get("status") in ("pending", "running", "streaming", "paused", "cancelling") and row.get("blocks")}
        reply = next(frame["data"] for frame in self.chat.read(since={
            "stamp": self.stamp, "first": self.turns[0]["id"], "last": self.turns[-1]["id"], "replies": replies,
        }) if frame["type"] == "session_loaded")
        self.chat._reply_delivered()
        window, turns = reply["window"], copy.deepcopy(reply["turns"])
        rows = {row["id"]: row for turn in self.turns for row in turn["rows"]}
        try:
            for turn in turns:
                turn["rows"] = [_taken(row, rows) for row in turn["rows"]]
        except KeyError:
            self.read()
            return reply
        # A read that does not say that the turns before it are as they were replaces them.
        at = next((at for at, turn in enumerate(self.turns) if turn["id"] == turns[0]["id"]), 0) if window.get("joins") else 0
        self.turns = [*self.turns[:at], *turns]
        self.revision, self.stamp, self.held, self.stale = window["revision"], window["stamp"], [], None
        self.at = len(self.chat.timeline)
        return reply

    def rows(self) -> list[dict]:
        """The rows as they are drawn; how far a running reply's stream was read is not."""
        return [{name: _drawn_blocks(value) if name == "blocks" else value for name, value in row.items() if name != "streamSeq"}
                for turn in self.turns for row in turn["rows"]]

    def _row(self, row_id: str) -> dict | None:
        return next((row for turn in self.turns for row in turn["rows"] if row["id"] == row_id), None)

    def _update(self, data: dict) -> None:
        if data["revision"] <= self.revision:
            return
        if data["previous"] != self.revision:
            self.stale = "an update was missed"
            return
        self.revision, self.stamp = data["revision"], data["stamp"]
        for change in copy.deepcopy(data["changes"]):
            getattr(self, "_" + change["kind"])(change)
            self._release()

    def _window_stale(self, change: dict) -> None:
        self.stale = change["reason"]

    def _turn_upsert(self, change: dict) -> None:
        turn = change["turn"]
        at = next((at for at, held in enumerate(self.turns) if held["id"] == turn["id"]), None)
        if at is not None:
            self.turns[at] = turn
        else:
            self.turns.append(turn)

    def _row_upsert(self, change: dict) -> None:
        turn = next((turn for turn in self.turns if turn["id"] == change["turnId"]), None)
        if turn is None:
            return      # it is before the page that was read
        rows, row = turn["rows"], change["row"]
        at = next((at for at, held in enumerate(rows) if held["id"] == row["id"]), None)
        if at is not None:
            rows[at] = row
        else:
            after = next((at for at, held in enumerate(rows) if held["id"] == change["afterRowId"]), len(rows) - 1)
            rows.insert(after + 1, row)

    def _row_of(self, change: dict) -> dict | None:
        """The row of a change; None when its turn is before the page that was read."""
        row = self._row(change["rowId"])
        assert row is not None or change["turnId"] not in {turn["id"] for turn in self.turns}, "a change of a row nobody has"
        return row

    def _item_upsert(self, change: dict) -> None:
        row = self._row_of(change)
        if row is None:
            return
        items = row.setdefault(change["list"], [])
        if "index" in change:
            assert change["index"] <= len(items), "an item past the end of its list"
            items[change["index"]:change["index"] + 1] = [change["item"]]
            return
        name = "path" if change["list"] == "callRoots" else "id"
        at = next((at for at, held in enumerate(items) if held.get(name) == change["item"].get(name)), len(items))
        items[at:at + 1] = [{**(items[at] if at < len(items) else {}), **change["item"]}]

    def _row_patch(self, change: dict) -> None:
        row = self._row_of(change)
        if row is None:
            return
        for name, value in change["fields"].items():
            row.pop(name, None) if value is None else row.__setitem__(name, value)

    def _release(self) -> None:
        waiting, self.held = self.held, []
        for data in waiting:
            self._text(data)

    def _text(self, data: dict) -> None:
        row = self._row(data["row_id"])
        if row is None or row.get("status") in ("done", "error", "cancelled", "interrupted"):
            return
        blocks, at, event = row.setdefault("blocks", []), data["item_index"], data["event"]
        if at > len(blocks):
            self.held.append(data)
            return
        block = blocks[at] if at < len(blocks) and blocks[at]["type"] == event["type"] else None
        had = block["text"] if block is not None else ""
        assert data["offset"] <= _units(had), "a piece of text was lost"
        fresh = event["text"].encode("utf-16-le", "surrogatepass")[2 * (_units(had) - data["offset"]):].decode("utf-16-le", "surrogatepass")
        if not fresh:
            return
        if block is None:
            block = {"type": event["type"], "id": data["item_id"], **{key: event[key] for key in ("task", "step") if key in event}}
            blocks[at:at + 1] = [block]
        block["text"] = had + fresh
        name = "content" if event["type"] == "text" else "thinking"
        row[name] = (row.get(name) or "") + (event.get("separator") or "" if not had else "") + fresh


_AROUND = ("order", "steeringReplyId", "continuedBy", "continues", "coveredBy",
           "siblingIndex", "siblingTotal", "prevSiblingId", "nextSiblingId")


def _held(row: dict) -> dict:
    last = row["blocks"][-1]
    return {"blocks": len(row["blocks"]), "last": last["id"],
            **({"text": _units(last["text"])} if last["type"] in ("text", "thinking") else {}),
            "content": _units(row.get("content") or ""), "thinking": _units(row.get("thinking") or "")}


def _taken(row: dict, held: dict[str, dict]) -> dict:
    """A row of the answer with what the client has of it."""
    if row.pop("same", False):
        return {**{name: value for name, value in held[row["id"]].items() if name not in _AROUND}, **row}
    if (kept := row.pop("kept", None)) is None:
        return row
    had = copy.deepcopy(held[row["id"]])
    begin = lambda text, units: text.encode("utf-16-le", "surrogatepass")[:2 * units].decode("utf-16-le", "surrogatepass")  # noqa: E731
    if "text" in kept:
        row["blocks"][0]["text"] = begin(had["blocks"][kept["blocks"]]["text"], kept["text"]) + row["blocks"][0]["text"]
    for name in ("content", "thinking"):
        if name in kept:
            row[name] = begin(had[name], kept[name]) + (row.get(name) or "")
    row["blocks"] = had["blocks"][:kept["blocks"]] + row["blocks"]
    if "tools" in row:
        row["tools"] = (had.get("tools") or [])[:kept["tools"]] + row["tools"]
    for change in kept["changed"]:
        row["blocks"][change["index"]] = change["block"]
        if "tool" in change:
            row["tools"][change["toolIndex"]] = change["tool"]
    return row


def _drawn_blocks(blocks: list[dict]) -> list[dict]:
    # Text a frame brought names no stored place; its place in the list is the same.
    return [{name: value for name, value in block.items() if name != "index"} for block in blocks]


def read_now(chat: LiveChat) -> list[dict]:
    """The rows whoever opens the conversation now is sent, from a store that never saw this run."""
    frame = next(frame for frame in chat.whole_read() if frame["type"] == "session_loaded")
    return [{name: _drawn_blocks(value) if name == "blocks" else value for name, value in row.items() if name != "streamSeq"}
            for turn in frame["data"]["turns"] for row in turn["rows"]]
