"""An import writes many nodes at a time, and the conversation is the one node by node writing makes.

The log is the only copy of a conversation: a batch cut at any byte, or with a
damaged line inside, is completed by the next import and every node is there once.
"""
from __future__ import annotations

import copy
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.state.store import SessionNodeWriter, SessionStore
from openprogram.state.store.session import session_node_writer
from openprogram.state.store.session.external_import import (
    antigravity, claude_code, codex, cursor, engine_turns, hermes, writer,
)
from openprogram.state.store.session.external_import.model import CURSOR, DEEPSEEK_HARNESS, ExternalSession, ToolBlock, Turn
from openprogram.state.store.session.files import session_log
from openprogram.state.store.session.files.session_log import SessionLog
from openprogram.state.store.session.nodes import Call
from tests.unit.store.session.test_session_node_writer_batch import SID, _folded, make_store  # noqa: F401 (fixture)

ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def fixed_time(monkeypatch):
    """What a source gives no time for gets the same one in every store."""
    monkeypatch.setattr(writer, "time", SimpleNamespace(time=lambda: 5000.0))


def _import(store: SessionStore, session: ExternalSession, **kw) -> None:
    if store.get_session(SID) is None:
        store.create_session(SID, "main", title=session.title)
    last = writer.write_turns(store, SID, copy.deepcopy(session), **kw)
    store.set_head(SID, last)




def _conversation(turns: int, *, tools: int = 2, size: int = 200) -> ExternalSession:
    return ExternalSession(
        agent=CURSOR, source_id="source", path=Path("source.db"), title="made",
        turns=[Turn(user_text=f"question {i}", timestamp=101.0 + i, ended_at=101.5 + i, model="m", blocks=[
            {"type": "thinking", "text": f"想 {i}"},
            *(ToolBlock(call_id=f"c{i}-{n}", name="Bash", arguments={"command": f"ls {n}"}, result="r" * size)
              for n in range(tools)),
            {"type": "text", "text": f"answer {i}"}]) for i in range(turns)])


def _claude(tmp_path):
    from tests.component.store.session.test_external_session_import import _claude_records, _jsonl
    _jsonl(tmp_path / "cc-1.jsonl", _claude_records())
    return claude_code.parse(tmp_path / "cc-1.jsonl")


def _codex(tmp_path):
    from tests.component.store.session.test_external_session_import import _codex_records, _jsonl
    _jsonl(tmp_path / "rollout-cx-1.jsonl", _codex_records(extra_turn=True))
    return codex.parse(tmp_path / "rollout-cx-1.jsonl")


def _deepseek(tmp_path):
    from tests.component.store.session.test_app_sync import DEEPSEEK_TURN, Apps
    apps = Apps(tmp_path)
    apps.deepseek("session-1", DEEPSEEK_TURN)
    return next(item for item in apps.items() if item.agent == DEEPSEEK_HARNESS).read()


def _antigravity(tmp_path):
    from tests.component.store.session.test_app_sync import _ag_turn
    from tests.component.store.session.test_app_sync import _antigravity as transcript
    transcript(tmp_path, "c1", _ag_turn("one", "first") + _ag_turn("two", "second"))
    return antigravity.parse(antigravity.conversations([tmp_path])[0])


def _hermes(tmp_path):
    from tests.component.store.session.test_hermes_cursor_import import _call, _hermes_store, _row, _session
    con = _hermes_store(tmp_path)
    _session(con, "main", 1000.0, title="Go tests")
    _row(con, "main", 1001.0, "user", "\x00json:" + json.dumps([
        {"type": "text", "text": "How do I run the tests?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}]))
    _row(con, "main", 1002.0, "assistant", "", reasoning="Check the Makefile.",
         calls=[_call("call_1", "read_file", {"path": "Makefile"}), _call("call_1", "terminal", {"command": "ls"})])
    _row(con, "main", 1003.0, "tool", "test: go test -race", call_id="call_1", name="read_file")
    _row(con, "main", 1004.0, "assistant", "Run them with -race.")
    _row(con, "main", 1005.0, "user", "Stopped before any answer")
    con.commit()
    con.close()
    return hermes.parse(hermes.conversations([tmp_path])[0])


def _cursor(tmp_path):
    from tests.component.store.session.test_hermes_cursor_import import _cli_chat
    _cli_chat(tmp_path, "main", [
        {"role": "user", "content": [{"type": "text", "text": "<user_query>Now the tests</user_query>"},
                                     {"type": "image", "image": "iVBORw0KGgo=", "mimeType": "image/png"}]},
        {"role": "assistant", "content": [{"type": "tool-call", "toolCallId": "c2", "toolName": "Shell",
                                           "input": {"command": "go test"}}]},
        {"role": "tool", "content": [{"type": "tool-result", "toolCallId": "c2", "toolName": "Shell",
                                      "output": {"type": "text", "value": "ok"}}]},
        {"role": "assistant", "content": "Done."}])
    return cursor.parse(cursor.conversations([tmp_path])[0])


SOURCES = {
    "claude-code": _claude, "codex": _codex, "deepseek": _deepseek, "antigravity": _antigravity,
    "hermes": _hermes, "cursor": _cursor,
    "long results": lambda _path: _conversation(3, size=60_000),
    "more than one batch": lambda _path: _conversation(120, tools=3),
}


@pytest.mark.parametrize("source", SOURCES.values(), ids=SOURCES)
def test_an_import_equals_node_by_node_writing(source, tmp_path, make_store, fixed_time, monkeypatch):
    (tmp_path / "source").mkdir()
    session = source(tmp_path / "source")
    assert session.turns
    batched, single = make_store("batched"), make_store("single")
    halfway = max(1, len(session.turns) // 2)
    begun = copy.deepcopy(session)
    begun.turns = begun.turns[:halfway]
    # The last turn of the first pass is still running; the second pass ends it, then a third adds nothing.
    passes = [(begun, {"open_turn": halfway - 1}), (session, {}), (session, {})]
    for turns, kw in passes:
        _import(batched, turns, **kw)
    writer._replies.clear()
    with monkeypatch.context() as patched:
        patched.setattr(session_node_writer, "BATCH_NODES", 1)
        for turns, kw in passes:
            _import(single, turns, **kw)
    assert _folded(batched) == _folded(single)
    puts = [record["data"]["payload"]["id"] for path in batched._session_dir(SID).rglob("*.jsonl")
            for record in session_log.read_log_file(path, containing=b'"node.put"')]
    assert len(puts) == len(set(puts)) == len(_folded(batched)["nodes"])


def test_a_long_import_costs_a_quarter_of_the_node_by_node_cpu(make_store, monkeypatch):
    session = _conversation(162, size=1500)  # 649 nodes and the root

    def cpu(name: str) -> float:
        best = float("inf")
        for attempt in range(3):
            store = make_store(f"{name}-{attempt}")
            store.create_session(SID, "main", title="t")
            turns = copy.deepcopy(session)
            begun = time.thread_time()
            writer.write_turns(store, SID, turns)
            best = min(best, time.thread_time() - begun)
        assert len(store._open(SID)[1].nodes_by_seq) == 649
        return best

    batched = cpu("batched")
    monkeypatch.setattr(session_node_writer, "BATCH_NODES", 1)
    assert cpu("single") >= 4 * batched


def _log_of(store: SessionStore) -> Path:
    [path] = store._session_dir(SID).rglob("*.jsonl")
    return path


def _first_pass(make_store, session) -> tuple[bytes, dict]:
    """The log of one whole import, and the nodes it holds."""
    store = make_store("whole")
    _import(store, session)
    return _log_of(store).read_bytes(), {node["id"]: node for node in _folded(store)["nodes"]}


def _import_over(make_store, name: str, log: bytes, session: ExternalSession, tmp_path: Path) -> dict:
    """Import again in a process that finds ``log``; the nodes the next reader finds."""
    folder = tmp_path / name / "default" / "chats" / SID
    folder.mkdir(parents=True)
    (folder / "main.jsonl").write_bytes(log)
    store = make_store(name)
    _import(store, session)
    puts = [record["data"]["payload"]["id"] for path in folder.rglob("*.jsonl")
            for record in session_log.read_log_file(path, containing=b'"node.put"')]
    assert len(puts) == len(set(puts)), name
    fresh = SessionStore(store.root_path)
    try:
        nodes = SessionLog(fresh._session_dir(SID)).list_history()
        branch = [message["id"] for message in fresh.get_branch(SID, fresh.get_session(SID)["head_id"])]
    finally:
        fresh.close()
    assert len({node["seq"] for node in nodes}) == len(nodes), name
    return {"nodes": {node["id"]: node for node in nodes}, "branch": branch}


def _without_seq(nodes: dict) -> dict:
    return {node_id: {key: value for key, value in node.items() if key != "seq"} for node_id, node in nodes.items()}


def test_a_batch_cut_at_any_byte_is_completed_by_the_next_import(tmp_path, make_store, fixed_time):
    session = _conversation(2)
    log, whole = _first_pass(make_store, session)
    branch = [node_id for node_id in whole if node_id.startswith("imp") and "_t_" not in node_id]
    ends = [i + 1 for i, byte in enumerate(log) if byte == 0x0A]
    cuts = {end + step for end in ends for step in (-1, 0, 1)} | set(range(0, len(log), 211))
    for cut in sorted(cut for cut in cuts if 0 <= cut <= len(log)):
        found = _import_over(make_store, f"cut-{cut}", log[:cut], session, tmp_path)
        assert found["nodes"] == whole, cut
        assert found["branch"] == branch, cut


def test_a_damaged_line_inside_a_batch_is_written_again(tmp_path, make_store, fixed_time):
    session = _conversation(2)
    log, whole = _first_pass(make_store, session)
    lines = log.splitlines(keepends=True)
    for number, line in enumerate(lines):
        for name, broken in (("byte", line[:40] + b"#" + line[41:]), ("hole", b"\0" * (len(line) - 1) + b"\n"),
                             ("joined", line[:-1])):
            damaged = b"".join([*lines[:number], broken, *lines[number + 1:]])
            found = _import_over(make_store, f"{name}-{number}", damaged, session, tmp_path)
            assert _without_seq(found["nodes"]) == _without_seq(whole), (name, number)


KILLED = textwrap.dedent("""
    import os, signal, sys
    from pathlib import Path
    from tests.component.store.session.test_batched_import import SID, SessionStore, _conversation, _import
    from openprogram.state.store.session.files import session_log

    left = int(sys.argv[2])
    write = os.write

    def cut_off(descriptor, data):
        global left
        if left > len(data):
            left -= len(data)
            return write(descriptor, data)
        write(descriptor, data[:left])
        if hasattr(signal, "SIGKILL"):
            os.kill(os.getpid(), signal.SIGKILL)
        os._exit(9)  # TerminateProcess, as the App's kill is on Windows

    store = SessionStore(Path(sys.argv[1]))
    store.create_session(SID, "main", title="made")
    session_log.os.write = cut_off
    _import(store, _conversation(20))
    print("finished")
""")


@pytest.mark.parametrize("written", [1, 700, 9_000, 26_001])
def test_a_process_killed_inside_a_batch_leaves_what_the_next_import_completes(tmp_path, make_store, written):
    script = tmp_path / "import.py"
    script.write_text(KILLED, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    root = tmp_path / "sessions"
    killed = subprocess.run([sys.executable, str(script), str(root), str(written)], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=120)
    assert killed.returncode in (-getattr(signal, "SIGKILL", 9), 9) and "finished" not in killed.stdout, killed.stderr[-2000:]
    store = SessionStore(root)
    session = _conversation(20)
    before = len(SessionLog(store._session_dir(SID)).list_history())
    assert before < 81
    _import(store, session)
    single = make_store("single")
    _import(single, session)
    assert _folded(store) == _folded(single)
    store.close()


def test_another_process_writes_between_two_batches(make_store, monkeypatch):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    other = SessionStore(store.root_path)
    monkeypatch.setattr(session_log, "_agent_log_name", None)
    theirs = iter(range(100))

    def meanwhile(_seconds):
        mine, session_log._agent_log_name = session_log._agent_log_name, (os.getpid(), "2-other.jsonl")
        SessionNodeWriter(other, SID).append(
            Call(id=f"theirs{next(theirs)}", role="code", name="x", caller="ROOT"))
        session_log._agent_log_name = mine

    monkeypatch.setattr(session_node_writer.time, "sleep", meanwhile)
    monkeypatch.setattr(session_node_writer, "BATCH_NODES", 10)
    SessionNodeWriter(store, SID).append_many(
        [Call(id=f"n{i}", role="code", name="x", caller="ROOT") for i in range(35)])
    nodes = SessionLog(store._session_dir(SID)).list_history()
    assert [node["seq"] for node in nodes] == list(range(38))
    assert {node["id"] for node in nodes} == {f"n{i}" for i in range(35)} | {f"theirs{i}" for i in range(3)}
    assert set(store._open(SID)[1].nodes_by_id) == {node["id"] for node in nodes}
    other.close()


# -- engine turns beside an import -------------------------------------------------


def test_an_engine_turn_waits_only_for_the_import_of_its_own_conversation():
    here, there = ("batch-test", "a"), ("batch-test", "b")
    entered = {key: threading.Event() for key in (here, there)}

    def turn(key):
        engine_turns.enter_running(key)
        entered[key].set()

    threads = [threading.Thread(target=turn, args=(key,), daemon=True) for key in (here, there)]
    since = engine_turns.started(there)
    with engine_turns.unchanged(there, since) as still:
        assert still
        for thread in threads:
            thread.start()
        assert entered[here].wait(10)  # started while the import of the other conversation runs
        assert not entered[there].wait(0.2) and not engine_turns.is_running(there)
    assert entered[there].wait(10)
    for thread in threads:
        thread.join(10)
    with engine_turns.unchanged(there, since) as still:
        assert not still
    for key in (here, there):
        engine_turns.leave_running(key)
    with engine_turns.unchanged(there, since) as still:
        assert not still  # It ended, and what was read before it is stale.
    with engine_turns.unchanged(there, engine_turns.started(there)) as still:
        assert still
