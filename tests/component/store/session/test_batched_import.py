"""An import writes a conversation in one transaction, and one that came in turn by turn is the same.

An import that was killed leaves nothing, and every node is there once after the next.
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
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.state.store import SessionNodeWriter, SessionStore
from openprogram.state.store.session import session_node_writer
from openprogram.state.store.session.external_import import (
    antigravity, claude_code, codex, cursor, engine_turns, hermes, writer,
)
from openprogram.state.store.session.external_import.model import CURSOR, DEEPSEEK_HARNESS, ExternalSession, ToolBlock, Turn
from openprogram.state.store.session.external_import.followed import session_id_for
from openprogram.state.store.session.nodes import Call
from tests.support.sources import bring_in
from tests.unit.store.session.test_session_node_writer_batch import SID, _stored, make_store  # noqa: F401 (fixture)

ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def fixed_time(monkeypatch):
    """What a source gives no time for gets the same one in every store."""
    monkeypatch.setattr(writer, "time", SimpleNamespace(time=lambda: 5000.0))


def _import(store: SessionStore, session: ExternalSession, **kw) -> str:
    bring_in(store, session, at=9000.0 + len(session.turns) + (not kw.get("running")), **kw)
    return session_id_for(session.agent, session.source_id)


def _held(store: SessionStore, session_id: str) -> dict:
    stored = _stored(store, session_id)
    stored["meta"]["imported_from"].pop("imported_at")
    return stored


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
def test_a_conversation_that_came_in_as_it_grew_equals_one_that_came_in_at_once(source, tmp_path, make_store, fixed_time):
    (tmp_path / "source").mkdir()
    session = source(tmp_path / "source")
    assert session.turns
    grown, whole = make_store("grown"), make_store("whole")
    begun = replace(session, turns=session.turns[:max(1, len(session.turns) // 2)])
    last = begun.turns[-1]
    part = replace(begun, turns=[*begun.turns[:-1], replace(last, blocks=last.blocks[:len(last.blocks) // 2])])
    # The last turn of the first passes is still running; the next pass ends it, then another adds nothing.
    for turns, kw in ((part, {"running": True}), (begun, {"running": True}), (session, {}), (session, {})):
        session_id = _import(grown, turns, **kw)
    assert _import(whole, session) == session_id
    assert _held(grown, session_id) == _held(whole, session_id)


def test_a_long_import_costs_a_quarter_of_the_node_by_node_cpu(make_store):
    session = _conversation(162, size=1500)  # 649 nodes and the root

    def cpu(write) -> float:
        begun = time.thread_time()
        write()
        return time.thread_time() - begun

    imported, best, single = make_store("imported"), [], []
    for attempt in range(3):
        session.source_id = f"source-{attempt}"
        best.append(cpu(lambda: _import(imported, session)))
        nodes = imported.get_nodes(session_id_for(CURSOR, session.source_id))
        assert len(nodes) == 649
        store = make_store(f"single-{attempt}")
        store.create_session(SID, "main", title="t")
        single.append(cpu(lambda: [SessionNodeWriter(store, SID).append(copy.deepcopy(node)) for node in nodes]))
    assert min(single) >= 4 * min(best)


KILLED = textwrap.dedent("""
    import os, signal, sys
    from pathlib import Path
    from tests.component.store.session.test_batched_import import SessionStore, _conversation, _import
    from openprogram.state.store.record.write import Write

    left = int(sys.argv[2])
    node = Write.node

    def cut_off(self, *args, **kwargs):
        global left
        left -= 1
        if left:
            return node(self, *args, **kwargs)
        if hasattr(signal, "SIGKILL"):
            os.kill(os.getpid(), signal.SIGKILL)
        os._exit(9)  # TerminateProcess, as the App's kill is on Windows

    store = SessionStore(Path(sys.argv[1]))
    Write.node = cut_off
    _import(store, _conversation(20))
    print("finished")
""")


@pytest.mark.parametrize("written", [1, 7, 40, 80])
def test_a_process_killed_inside_an_import_leaves_nothing_and_the_next_one_is_whole(tmp_path, make_store, written):
    script = tmp_path / "import.py"
    script.write_text(KILLED, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    root = tmp_path / "sessions"
    killed = subprocess.run([sys.executable, str(script), str(root), str(written)], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=120)
    assert killed.returncode in (-getattr(signal, "SIGKILL", 9), 9) and "finished" not in killed.stdout, killed.stderr[-2000:]
    store = SessionStore(root)
    session = _conversation(20)
    session_id = session_id_for(CURSOR, "source")
    assert not store.is_created(session_id) and store.list_sessions(limit=5) == []
    _import(store, session)
    single = make_store("single")
    _import(single, session)
    assert _held(store, session_id) == _held(single, session_id)
    store.close()


def test_another_process_writes_between_two_batches(make_store, monkeypatch):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    other = SessionStore(store.root_path)
    theirs = iter(range(100))

    def meanwhile(_seconds):
        SessionNodeWriter(other, SID).append(
            Call(id=f"theirs{next(theirs)}", role="code", name="x", caller="ROOT"))

    # The writer's own ``time``: another thread of this process that sleeps writes nothing here.
    monkeypatch.setattr(session_node_writer, "time", SimpleNamespace(time=time.time, sleep=meanwhile))
    monkeypatch.setattr(session_node_writer, "BATCH_NODES", 10)
    SessionNodeWriter(store, SID).append_many(
        [Call(id=f"n{i}", role="code", name="x", caller="ROOT") for i in range(35)])
    assert {node.id for node in store.get_nodes(SID)} == {f"n{i}" for i in range(35)} | {f"theirs{i}" for i in range(3)}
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
