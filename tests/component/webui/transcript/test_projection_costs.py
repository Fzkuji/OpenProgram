"""What the map, the live run and one opened call cost in a long conversation: counts, or CPU time where a count says nothing."""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path

import pytest

from openprogram.interfaces.server.websocket_actions.session.tool_output import handle_get_full_tool_output
from openprogram.runtime.execution.projections import dag
from openprogram.state.store import SessionStore
from openprogram.state.store.session.conversation import Conversation
from openprogram.state.store.session.graph import branches
from tests.support.store_costs import Work

SID = "long"
NODES = 18_000
STRUCTURE_CPU_MS = 80


@pytest.fixture
def store(tmp_path: Path, monkeypatch):
    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    store.create_session(SID, "main")
    yield store
    store.close()


def _fill(store: SessionStore, nodes: int, calls: int) -> None:
    """Turns of a prompt, a reply and its calls, written to the record at once."""
    record: Conversation = store._open(SID)[1]
    with record.record.write() as write:
        before = None
        for turn in range(nodes // (calls + 2)):
            prompt = write.node(f"q{turn}", "user", predecessor=before, brief="a question")
            before = write.node(f"r{turn}", "llm", predecessor=prompt, brief="an answer")
            for call in range(calls):
                write.node(f"r{turn}_t_c{call}", "code", name="bash", caller=before, brief="ls")
    record.forget()


def test_the_structure_of_a_long_conversation_is_read_within_its_limit(store) -> None:
    _fill(store, NODES, 88)
    costs = []
    for _ in range(5):
        began = time.thread_time()
        rows = store.structure(SID)
        costs.append((time.thread_time() - began) * 1000)
    assert len(rows) >= NODES - 90
    assert min(costs) <= STRUCTURE_CPU_MS, costs


def test_opening_one_call_reads_that_call(store, monkeypatch) -> None:
    calls = 1_800
    blocks = [{"type": "tool", "tool": "bash", "tool_call_id": f"k{at}", "input": "{}", "result": f"out {at}", "is_error": False}
              for at in range(calls)]
    store.append_message(SID, {"id": "q", "role": "user", "content": "go"})
    store.append_message(SID, {"id": "r", "role": "assistant", "content": "done", "predecessor": "q",
                               "extra": json.dumps({"blocks": blocks})})
    store.append_message(SID, {"id": "r_t_k900", "role": "tool", "content": "out 900", "function": "bash", "caller": "r",
                               "extra": json.dumps({"tool_use": {"tool_call_id": "k900"}})})
    work, sent = Work(monkeypatch), []

    class Socket:
        async def send_text(self, text: str) -> None:
            sent.append(json.loads(text)["data"])

    def ask(name: str) -> None:
        asyncio.run(handle_get_full_tool_output(Socket(), {"session_id": SID, "message_id": "r", "node_id": name}))

    store.get_session(SID)
    steps, statements, nodes = work.of(lambda: ask("k900"))
    assert sent[-1]["result"] == "out 900"
    assert steps <= 1_500 and statements <= 25 and nodes <= 2, (steps, statements, nodes)
    ask("no such call")
    assert sent[-1]["error"] == "tool output not found"


def test_a_restart_reads_what_was_left_open_and_not_the_conversation(store, monkeypatch) -> None:
    _fill(store, 2_000, 88)
    store.append_message(SID, {"id": "left", "role": "assistant", "content": "", "status": "running", "predecessor": "r0"})
    read = []
    monkeypatch.setattr(Conversation, "all_nodes", lambda self, real=Conversation.all_nodes: read.append("all") or real(self))
    assert dag.reconcile_interrupted_runs() == 1
    assert store.get_node(SID, "left").metadata["status"] == "interrupted"
    assert read == []


def test_a_live_run_spends_a_tenth_of_its_time_on_the_map(monkeypatch) -> None:
    """The map of a long conversation takes long to build: between two of them the run has nine times as long to itself."""
    from openprogram.host._platform import changes
    from openprogram.state.store.session.change_notices import RECORDS_TOPIC

    took, built = 0.05, []

    def build(_session_id):
        built.append(time.monotonic())
        time.sleep(took)
        return {"graph": [{"id": str(len(built))}], "active": None}

    monkeypatch.setattr(branches, "build_branches_payload", build)
    monkeypatch.setattr(dag, "build_exec_dag", lambda *_: None)
    monkeypatch.setattr(dag, "LIVE_FIRST_GAP_SECONDS", 0.01)
    sent, last = [], threading.Event()

    def sink(frame) -> None:
        sent.append(frame["data"]["graph"][0]["id"])
        if len(sent) >= 3:
            last.set()

    with dag.live_progress(SID, "reply", "f", on_event=sink):
        while not last.wait(0.01):
            changes.signal(RECORDS_TOPIC, SID)
        during = list(built)
    gaps = [later - earlier for earlier, later in zip(during, during[1:])]
    # The monotonic clock moves in steps of 16 ms on Windows.
    assert min(gaps) >= took * (1 + dag.LIVE_MAP_SHARE) * 0.95 - (0.032 if os.name == "nt" else 0), gaps
    assert len(built) > len(during), "the map the run ends with goes out"


def test_a_map_left_out_is_built_when_its_time_comes(monkeypatch) -> None:
    from openprogram.host._platform import changes
    from openprogram.state.store.session.change_notices import RECORDS_TOPIC

    built, twice = [], threading.Event()

    def build(_session_id):
        built.append(1)
        time.sleep(0.03)
        if len(built) == 2:
            twice.set()
        return {"graph": [], "active": None}

    monkeypatch.setattr(branches, "build_branches_payload", build)
    monkeypatch.setattr(dag, "build_exec_dag", lambda *_: None)
    monkeypatch.setattr(dag, "LIVE_FIRST_GAP_SECONDS", 0.01)
    with dag.live_progress(SID, "reply", "f", on_event=lambda _frame: None):
        while not built:
            time.sleep(0.005)
        time.sleep(0.06)
        changes.signal(RECORDS_TOPIC, SID)      # one write, and no other after it
        assert twice.wait(10)
