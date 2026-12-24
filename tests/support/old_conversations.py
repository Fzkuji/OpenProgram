"""Conversations of the old form, written by the last program that wrote it.

They are kept in ``tests/fixtures/old_conversations.json``. No program writes
this form any more, so the file is not made again.
"""
from __future__ import annotations

import base64
import json
import time
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

from openprogram.state.store.record.packing import dumps
from openprogram.state.store.record.record import folder_name

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "old_conversations.json"
#: What the program that wrote them read from them.
READ = FIXTURE.with_name("old_conversations_read.json")
#: The time of the first message. A test may not depend on the day it runs.
START = 1_700_000_000.0
PICTURE = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def unpack(state: Path, *only: str) -> Path:
    """Put the kept conversations into the state directory ``state``."""
    for name, content in json.loads(FIXTURE.read_text(encoding="utf-8")).items():
        if only and not any(id in name.split("/") for id in only):
            continue
        path = state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(content["bytes"]) if isinstance(content, dict) else content.encode("utf-8"))
    return state


def folder(state: Path, id: str) -> Path:
    return state / "projects" / "default" / "chats" / id


def write_long(state: Path, id: str, turns: int, *, calls: int = 5, characters: int = 2_000) -> int:
    """Write the log of a conversation with so many turns line by line, as the old form is defined; how many nodes it has."""
    place = folder(state, id)
    place.mkdir(parents=True)
    text = "".join(chr(97 + at * 7 % 26) if at % 6 else " " for at in range(characters))
    lines: list[tuple[str, dict[str, Any]]] = [("meta.patch", {"set": {
        "id": id, "title": "Long", "created_at": START, "updated_at": START, "head_id": f"a{turns - 1}"}})]

    def put(node: str, role: str, output: str, **about: Any) -> None:
        lines.append(("node.put", {"payload": {"id": node, "created_at": START + len(lines), "seq": len(lines), "role": role, "name": "",
                                               "input": None, "output": output, "caller": "ROOT", "predecessor": None, "reads": [],
                                               "metadata": {}, **about}}))
    for turn in range(turns):
        put(f"u{turn}", "user", f"Question {turn}", predecessor=f"a{turn - 1}" if turn else "ROOT")
        blocks: list[dict[str, Any]] = [{"type": "tool", "tool": "bash", "tool_call_id": f"c{turn}.{at}", "input": "{}",
                                         "result": f"{turn}.{at} {text}", "is_error": False, "round_start": True} for at in range(calls)]
        blocks.append({"type": "text", "text": f"Answer {turn}", "round_start": True})
        put(f"a{turn}", "llm", f"Answer {turn}", name="m-1", predecessor=f"u{turn}",
            metadata={"status": "completed", "extra": json.dumps({"blocks": blocks})})
        for at in range(calls):
            put(f"c{turn}.{at}", "code", f"{turn}.{at} {text}", name="bash", input={}, caller=f"a{turn}",
                metadata={"tool_call_id": f"c{turn}.{at}", "status": "completed"})
    with open(place / "main.jsonl", "wb") as log:
        for at, (kind, data) in enumerate(lines):
            log.write(signed({"ts": at + 1, "type": kind, "data": data}).encode() + b"\n")
    return len(lines) - 1


def signed(line: dict[str, Any]) -> str:
    """A line of a log, with the checksum its reader asks for."""
    body = json.dumps(line, separators=(",", ":"))[:-1]
    return body + f',"crc":"{zlib.crc32(body.encode()):08x}"}}'


def files(place: Path) -> dict[str, bytes]:
    """What a folder holds, by relative path."""
    return {path.relative_to(place).as_posix(): path.read_bytes() for path in sorted(place.rglob("*")) if path.is_file()}


def old_files(state: Path, id: str) -> dict[str, bytes]:
    """The old conversation, with what its turns' files were before, wherever it is now."""
    before = state / "conversations-before" / folder_name(id)
    place = folder(state, id)
    found = files(before if before.exists() else place)
    beside = place.parent / ".file-recovery" / id
    return {**{f".file-recovery/{name}": content for name, content in files(beside).items()}, **found}
