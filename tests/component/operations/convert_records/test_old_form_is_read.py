"""The converter reads the old form as the program that wrote it did.

What that program read is kept beside the conversations (``tests/support/old_conversations.py``).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from openprogram.operations.convert_records import old_log
from openprogram.operations.convert_records.old_view import OldView
from tests.support.old_conversations import READ, folder

KEPT: dict[str, Any] = json.loads(READ.read_text(encoding="utf-8"))


@pytest.mark.parametrize("id", KEPT)
def test_nodes_fields_and_branches_are_those_the_old_program_read(state: Path, id: str) -> None:
    old = old_log.read(folder(state, id))
    kept = KEPT[id]
    assert old.damaged == 0
    assert {node["id"]: node for node in old.nodes} == kept["nodes"]
    assert old.meta == kept["meta"]
    view = OldView(old, id)
    assert view.chain(view.head) == kept["active"]
    assert {tip.head: view.chain(tip.head) for tip in view.tips()} == kept["branches"]


def test_damage_costs_only_the_line_it_is_in(state: Path) -> None:
    log = next(folder(state, "helpers").glob("agents/*.jsonl"))
    whole = log.read_bytes()
    before = old_log.read(folder(state, "helpers"))
    for end, damaged in ((b"00000000 {\"type\":\"node.p", 0), (b"00000000 {\"type\":\"node.p\n", 1)):  # a kill leaves the first
        log.write_bytes(whole + end)
        after = old_log.read(folder(state, "helpers"))
        assert (after.nodes, after.damaged) == (before.nodes, damaged)


def _spoil(state: Path, id: str, *pieces: bytes) -> OldView:
    """The conversation as it is read once the first line with each of the pieces cannot be."""
    log = next(folder(state, id).glob("agents/*.jsonl"))
    lines = log.read_bytes().split(b"\n")
    for piece in pieces:
        at = next(at for at, line in enumerate(lines) if piece in line)
        lines[at] = lines[at].replace(piece, piece[::-1])
    log.write_bytes(b"\n".join(lines))
    old = old_log.read(folder(state, id))
    assert old.damaged == len(pieces)
    return OldView(old, id)


def test_what_came_before_a_lost_message_stays_on_its_branch(state: Path) -> None:
    view = _spoil(state, "rewound", b'"payload":{"id":"u2"')
    assert view.chain("a3b") == ["u1", "a1", "a2", "u3b", "a3b"]
    assert [id for id, node in view.nodes.items() if node["metadata"].get("unreadable_before")] == ["a2"]


def test_a_summary_stands_for_the_messages_that_are_left_of_its_own(state: Path) -> None:
    view = _spoil(state, "summarized", b'"payload":{"id":"u2"')
    assert [view.covered(node) for node in view.nodes.values() if node["id"].startswith("summary_")] == [
        ["u1", "a1", "a2", "u3", "a3"], ["u1", "a1", "a2", "u3", "a3", "u4", "a4", "u5", "a5", "u6", "a6"]]


def test_reading_opens_no_file_to_write(state: Path) -> None:
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in state.rglob("*") if path.is_file()}
    for id in KEPT:
        old_log.read(folder(state, id))
    assert before == {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in state.rglob("*") if path.is_file()}
