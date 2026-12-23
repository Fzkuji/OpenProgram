"""``checkpoint/nodes.json``: a cold open reads the tree, and a text when something asks for it."""
from __future__ import annotations

import copy
import json
import pickle
import random
import shutil
from pathlib import Path

import orjson
import pytest

from openprogram.state.store import SessionStore
from openprogram.state.store.session.files import node_index, session_log
from openprogram.state.store.session.files.node_index import NodeUnreadable, UnreadDict
from openprogram.state.store.session.files.session_log import SessionLog
from openprogram.state.store.session.reading.index_refresh import refresh

LONG = "a text of some length. " * 40


@pytest.fixture(autouse=True)
def _index_at_once(monkeypatch):
    monkeypatch.setattr(session_log, "CHECKPOINT_MIN_BYTES", 1)


@pytest.fixture
def lines_read(monkeypatch) -> list:
    """The ranges of the logs read for texts."""
    read = []
    original = node_index._records_at
    monkeypatch.setattr(node_index, "_records_at",
                        lambda handle, span: (read.append(span), original(handle, span))[1])
    return read


def _whole(root: Path, scratch: Path) -> list[dict]:
    """The nodes as the logs alone give them."""
    copied = scratch / f"copy-{random.random()}"
    shutil.copytree(root, copied, ignore=shutil.ignore_patterns("checkpoint"))
    return SessionLog(copied).list_history()


def _random_record(rng: random.Random, log: SessionLog, ids: list[str], traced: set[str]) -> None:
    text = rng.choice(["", "short", LONG, LONG + str(rng.random()), "会话" * 300])
    kind = rng.choice(["put", "put", "patch", "patch", "stream", "stream", "stream", "whole metadata", "delete"])
    if kind == "put" or not ids:
        node_id = f"n{len(ids)}"
        ids.append(node_id)
        node = {"id": node_id, "seq": len(ids), "role": rng.choice(["user", "llm", "code"]), "name": "", "output": text,
                "metadata": {"status": "running", "note": text[:rng.choice([5, 400])]}}
        if rng.random() < 0.7:
            node.update(created_at=1.5, input=rng.choice([None, {}, {"command": text}]), caller="",
                        predecessor=rng.choice([None, *ids]), reads=rng.choice([[], ["n0"], [f"n{n}" for n in range(60)]]))
        log.write_history(len(ids), "user", node_id, node)
        return
    node_id = rng.choice(ids)
    if kind in ("patch", "stream"):
        traced.add(node_id)
    if kind == "patch":
        extra = {"extra": json.dumps({"blocks": [{"type": "text", "text": text * rng.choice([1, 20])}], "stream_seq": 1})}
        log.patch_node(node_id, rng.choice([{}, {"output": text}, {"input": {"a": text}}, {"predecessor": "n0"}]),
                       rng.choice([{"status": "done"}, extra, {"covers_ids": ids[:3]}, {"new": text}]))
    elif kind == "stream":
        log.stream_node(node_id, rng.choice([
            {"text": [0, " more"], "output_tail": " more", "stream_seq": 2},
            {"from": 0, "blocks": [{"type": "text", "text": text}], "stream_seq": 3},
            {"from": 1, "blocks": [{"type": "tool", "result": text}], "output": text, "stream_seq": 4}]))
    elif kind == "whole metadata":
        # No writer of today sets it whole, and never did on a reply with a trace.
        if node_id not in traced:
            blocks = [{"type": "text", "text": text}]
            log.patch_node(node_id, {"metadata": {"extra": json.dumps({"blocks": blocks}), "status": "error"}})
    elif rng.random() < 0.3:
        log.delete_nodes([node_id])
        ids.remove(node_id)


@pytest.mark.parametrize("seed", range(12))
def test_the_index_gives_every_node_as_the_whole_log_does(tmp_path: Path, seed: int):
    """Whatever the lines, and however often the index was brought up to date from itself."""
    rng = random.Random(seed)
    root = tmp_path / "s"
    log = SessionLog(root)
    ids: list[str] = []
    traced: set[str] = set()
    for _round in range(5):
        for _record in range(25):
            _random_record(rng, log, ids, traced)
        SessionLog(root).list_history()  # A cold open: reads the index, adds the new lines, stores it.
        cold = SessionLog(root)
        found = cold._from_nodes()
        assert found is not None and sum(position.offset for position in found.positions.values()) == \
            (root / "main.jsonl").stat().st_size
        assert [dict(node) for node in cold.list_history()] == _whole(root, tmp_path)


def _conversation(store: SessionStore, turns: int = 6, text: str = LONG, sid: str = "s") -> None:
    store.create_session(sid, "main")
    before = None
    for turn in range(turns):
        store.append_message(sid, {"id": f"u{turn}", "role": "user", "content": f"question {turn} {text}",
                                   "predecessor": before})
        store.append_message(sid, {"id": f"a{turn}", "role": "assistant", "content": f"answer {turn} {text}",
                                   "predecessor": f"u{turn}"})
        store.append_message(sid, {"id": f"t{turn}", "role": "tool", "function": "bash", "content": f"result {turn} {text}",
                                   "caller": f"a{turn}", "predecessor": None}, advance_head=False)
        before = f"a{turn}"
    store.append_message(sid, {"id": "side", "role": "assistant", "content": f"another answer {text}",
                               "predecessor": "u1"}, advance_head=False)
    store.update_session(sid, head_id=before)


def _cold(root: Path) -> SessionStore:
    """A store of a process that has read nothing, with the index of its conversation on disk."""
    SessionStore(root)._open("s")
    return SessionStore(root)


def test_the_tree_is_read_without_a_text(tmp_path: Path, lines_read):
    _conversation(SessionStore(tmp_path))
    store = _cold(tmp_path)
    lines_read.clear()
    assert store.get_session("s")["head_id"] == "a5"
    assert store.get_branch_ids("s") == [f"{kind}{turn}" for turn in range(6) for kind in "ua"]
    assert {row["head_msg_id"] for row in store.list_branches("s")} == {"a5", "side"}
    assert len(store.transcript_shape("s").rows) >= 13
    assert len(store.get_branch_outline("s")) == 12
    assert len(store.get_nodes("s")) == 19
    assert lines_read == []
    # One text costs its own line.
    assert store.get_messages_by_id("s", ["u3"])[0]["content"].startswith("question 3")
    assert len(lines_read) == 1


def test_what_is_read_for_a_text_does_not_depend_on_the_others(tmp_path: Path, lines_read):
    """The bytes read for the last answer are its own, in a short and in a long conversation."""
    read = []
    for name, turns, text in (("short", 6, LONG), ("long", 60, LONG), ("heavy", 6, LONG)):
        root = tmp_path / name
        store = SessionStore(root)
        _conversation(store, turns, text)
        if name == "heavy":
            store.update_node("s", "t0", output=LONG * 500)
        store = _cold(root)
        lines_read.clear()
        store.get_messages_by_id("s", [store.get_session("s")["head_id"]])
        read.append(sum(end - start for _log, start, end in lines_read))
    assert max(read) - min(read) < 20  # The turn's number is one digit longer.


def test_rows_with_texts_still_in_the_log_are_the_same_rows(tmp_path: Path):
    _conversation(SessionStore(tmp_path))
    texts = _cold(tmp_path).get_branch("s")
    outline = _cold(tmp_path).get_branch_outline("s")
    assert [json.loads(json.dumps(row)) for row in outline] == [json.loads(json.dumps(row)) for row in texts]
    assert outline == texts


def test_an_unread_dict_hands_on_its_whole_content():
    class Source:
        asked = 0

        def value(self, name):
            self.asked += 1
            return {"output": LONG, "input": None}[name]

    source = Source()
    held = UnreadDict({"id": "a", "output": node_index.UNREAD, "input": node_index.UNREAD}, source)
    plain = {"id": "a", "output": LONG, "input": None}
    assert held["id"] == "a" and "output" in held and list(held) == list(plain) and len(held) == 3
    assert (None in (held,)) is False
    held.copy_unread()
    assert source.asked == 0  # Its keys, a test for None and a copy that stays unread need no text.
    assert held == plain and plain == held and held != {**plain, "id": "b"}
    assert dict(held) == plain and {**held} == plain and held.copy() == plain and copy.copy(held) == plain
    assert json.loads(json.dumps(held)) == plain
    assert json.loads(session_log._json_dumps_bytes(held)) == plain
    assert pickle.loads(pickle.dumps(held)) == plain
    assert list(held.items()) == list(plain.items()) and list(held.values()) == list(plain.values())
    assert held | {"x": 1} == plain | {"x": 1} and {"x": 1} | held == {"x": 1} | plain
    held["output"] = "set"
    assert held["output"] == "set" and held.pop("input", 1) is None and held.setdefault("output", 2) == "set"
    # A serializer that walks past the methods fails; it never writes the mark as a text.
    with pytest.raises(orjson.JSONEncodeError):
        orjson.dumps(UnreadDict({"output": node_index.UNREAD}, source), default=str)


def test_a_write_to_an_unread_node_is_what_everyone_reads(tmp_path: Path):
    _conversation(SessionStore(tmp_path))
    store = _cold(tmp_path)
    store.update_node("s", "a2", output="corrected", metadata={"rating": "good"})
    for reader in (store, SessionStore(tmp_path)):
        row = reader.get_messages_by_id("s", ["a2"])[0]
        assert row["content"] == "corrected"
        assert reader.get_node("s", "a2").metadata["rating"] == "good"
        assert reader.get_messages_by_id("s", ["t2"])[0]["content"].startswith("result 2")


@pytest.mark.parametrize("damage", ["cut", "byte", "header", "head", "version", "empty"])
def test_a_damaged_index_is_made_again_from_the_logs(tmp_path: Path, damage: str):
    _conversation(SessionStore(tmp_path))
    expected = _cold(tmp_path).get_messages("s")
    index = next(tmp_path.rglob("nodes.json"))
    whole = index.read_bytes()
    damaged = {
        "cut": whole[:-40], "byte": whole.replace(b'"a3"', b'"a9"'), "header": whole[5:],
        "head": whole.replace(b'"head_id":"a5"', b'"head_id":"a4"'),
        "version": whole.replace(b'"version":', b'"version":9', 1), "empty": b""}[damage]
    assert damaged != whole
    index.write_bytes(damaged)
    store = SessionStore(tmp_path)
    assert store.get_messages("s") == expected and store.get_session("s")["head_id"] == "a5"
    assert index.read_bytes() == whole


def test_a_reader_finds_its_text_after_the_log_was_written_anew_or_the_folder_moved(tmp_path: Path):
    """Nodes handed out before the change are read after it."""
    _conversation(SessionStore(tmp_path))
    store = _cold(tmp_path)
    nodes = {node.id: node for node in store.get_nodes("s")}
    folder = store._session_dir("s")
    # Another process writes the log anew: every line starts at another byte.
    lines = (folder / "main.jsonl").read_bytes().splitlines(keepends=True)
    first = session_log.encode_record(1, "meta.patch", {"set": {"note": "x"}})
    (folder / "main.jsonl").write_bytes(first + b"".join(lines))
    assert nodes["a1"].output.startswith("answer 1")
    # And moves the folder.
    moved = folder.with_name("moved")
    folder.rename(moved)
    store._session_dir = lambda _sid: moved
    assert nodes["a2"].output.startswith("answer 2")


def test_a_moved_folder_costs_no_read_of_the_whole_log(tmp_path: Path, monkeypatch):
    """The lines are where they were in it: a holder of many rows reads each as before."""
    _conversation(SessionStore(tmp_path))
    store = _cold(tmp_path)
    nodes = store.get_nodes("s")
    folder = store._session_dir("s")
    moved = folder.with_name("moved")
    folder.rename(moved)
    store._session_dir = lambda _sid: moved
    monkeypatch.setattr(SessionLog, "fold_whole", lambda _self: pytest.fail("the whole log was read"))
    assert [node.output for node in nodes if node.id == "a2"][0].startswith("answer 2")


def test_a_line_damaged_after_the_index_was_written_costs_its_message_only(tmp_path: Path):
    """The index still names the line; the conversation opens without it, as from the log alone."""
    _conversation(SessionStore(tmp_path))
    store = _cold(tmp_path)
    assert len(store.get_branch_ids("s")) == 12
    log = next(store._session_dir("s").rglob("*.jsonl"))
    body = log.read_bytes()
    log.write_bytes(body.replace(b"question 4", b"question 5", 1))
    rows = store.get_messages("s")
    assert "u4" not in {row["id"] for row in rows} and len(rows) == 18
    assert rows == SessionStore(tmp_path).get_messages("s")
    assert store.get_branch_ids("s") == [f"{kind}{turn}" for turn in range(6) for kind in "ua" if kind + str(turn) != "u4"]


def test_a_removed_branch_is_not_listed_in_place_of_the_one_added_after_it(tmp_path: Path):
    store = SessionStore(tmp_path)
    _conversation(store)
    assert {row["head_msg_id"] for row in store.list_branches("s")} == {"a5", "side"}
    store.delete_branch_tail("s", "side")
    store.append_message("s", {"id": "later", "role": "assistant", "content": "b", "predecessor": "u1"}, advance_head=False)
    assert {row["head_msg_id"] for row in store.list_branches("s")} == {"a5", "later"}


def test_a_text_that_is_gone_is_an_error_and_not_an_empty_text(tmp_path: Path):
    _conversation(SessionStore(tmp_path))
    store = _cold(tmp_path)
    node = store.get_node("s", "a1")
    (store._session_dir("s") / "main.jsonl").write_bytes(b"")
    with pytest.raises(NodeUnreadable):
        node.output


def _as_an_earlier_version_left_it(store: SessionStore) -> Path:
    """The conversation with that version's checkpoint, the whole fold, and no index."""
    log = SessionLog(store._session_dir("s"))
    folded = log.fold_whole()
    progress = log._fold_progress
    checkpoint = log.path / "checkpoint"
    shutil.rmtree(checkpoint)
    session_log._write_checkpoint(log.path, "fold.json", {
        "version": session_log._CHECKPOINT_VERSION, "newest": progress.newest, "skipped_lines": 0,
        "positions": session_log._checkpoint_positions(log.path, progress.positions),
        "nodes": folded.nodes, "meta": folded.meta, "files": {}, "run_rows": []})
    return checkpoint


def test_a_conversation_of_an_earlier_version_opens_as_it_did_and_gets_the_index_afterwards(tmp_path: Path, monkeypatch):
    _conversation(SessionStore(tmp_path))
    expected = SessionStore(tmp_path).get_messages("s")
    checkpoint = _as_an_earlier_version_left_it(SessionStore(tmp_path))

    parsed = []
    original = session_log.decode_line
    monkeypatch.setattr(session_log, "decode_line", lambda line: (parsed.append(1), original(line))[1])
    store = SessionStore(tmp_path)
    assert store.get_messages("s") == expected
    assert parsed == [], "the earlier checkpoint is still read in place of the log"
    assert not (checkpoint / "nodes.json").exists()
    assert "s" in store._drain_search_queues()[0], "what brings the search index up to date is told"

    refresh(SessionStore(tmp_path), ["s"])
    assert (checkpoint / "nodes.json").is_file() and not (checkpoint / "fold.json").exists()
    assert SessionStore(tmp_path).get_messages("s") == expected


def test_the_index_is_brought_up_to_date_beside_rows_and_facts_that_hold(tmp_path: Path, monkeypatch):
    """The sweep over all conversations gives those of an earlier version theirs."""
    _conversation(SessionStore(tmp_path))
    store = SessionStore(tmp_path)
    refresh(store, ["s"])
    checkpoint = _as_an_earlier_version_left_it(store)
    refresh(store, ["s"])
    assert (checkpoint / "nodes.json").is_file()
    written = (checkpoint / "nodes.json").stat().st_mtime_ns
    folds = []
    monkeypatch.setattr(SessionLog, "write_nodes", lambda _self: folds.append(1))
    refresh(store, ["s"])
    assert folds == [] and (checkpoint / "nodes.json").stat().st_mtime_ns == written


def test_a_compacted_conversation_reads_only_what_the_summary_left(tmp_path: Path, lines_read):
    from openprogram.runtime.context.compaction.persistence import Persister, rendered_history

    store = SessionStore(tmp_path)
    _conversation(store)
    whole = rendered_history(store, "s")
    summary = Persister().insert_summary_node("s", summary_text="what was said " * 30, cut_idx=8, history=whole, db=store)
    expected = rendered_history(store, "s")
    assert [row["id"] for row in expected] == [summary, "u4", "a4", "u5", "a5"]
    store = _cold(tmp_path)
    lines_read.clear()
    assert rendered_history(store, "s") == expected
    # The summary and the two turns after it; none of the eight messages it stands for.
    assert sum(end - start for _log, start, end in lines_read) < 6 * (len(LONG) + 600)
