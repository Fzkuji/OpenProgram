"""Function progress frames retain an addressable transcript identity."""
import threading
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("caller", ["", "assistant-reply"])
def test_live_progress_addresses_top_level_function_card(monkeypatch, caller):
    from openprogram.runtime.execution.projections import dag as _exec_dag
    from openprogram.state.store.session.graph import branches as branch

    tree = {"path": "function-node", "name": "gui_agent", "status": "running",
            "children": [{"path": "step", "name": "planning", "status": "running"}]}
    monkeypatch.setattr(_exec_dag, "build_exec_dag", lambda *_args: tree)
    monkeypatch.setattr(branch, "build_branches_payload", lambda *_args: {})
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: SimpleNamespace(invalidate_cache=lambda *_: None))
    received = threading.Event()
    frames = []

    def sink(frame):
        if frame.get("type") == "chat_response":
            frames.append(frame)
            received.set()

    with _exec_dag.live_progress("session", caller, "gui_agent", on_event=sink):
        assert received.wait(30), "no progress before the function returns"
        assert frames[0]["data"]["msg_id"] == (caller or "function-node")
        assert frames[0]["data"]["tree"]["children"][0]["status"] == "running"


def test_what_ran_inside_a_call_is_shown_under_it_once_the_call_has_a_node(monkeypatch, tmp_path):
    from openprogram.runtime.execution.projections import dag as _exec_dag
    from openprogram.state.store import SessionNodeWriter
    from openprogram.state.store.session.nodes import ROLE_CODE, ROLE_LLM, Call
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    store.create_session("s", "main")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    writer = SessionNodeWriter(store, "s")
    writer.append(Call(id="reply", role=ROLE_LLM, output="done", predecessor="ROOT"))
    writer.append(Call(id="program", role=ROLE_CODE, name="report", caller="reply", output="the report",
                       metadata={"within_tool_call_id": "c1", "status": "completed"}))

    def shown(node: dict) -> tuple:
        return node["name"], [shown(child) for child in node.get("children") or []]

    reply = _exec_dag.build_exec_dag_by_id("s", "reply")
    assert [shown(child) for child in reply["children"]] == [("report", [])]
    writer.append(Call(id="reply_t_c1", role=ROLE_CODE, name="ptc_execute", caller="reply", output="printed",
                       metadata={"tool_call_id": "c1", "status": "completed"}))
    assert shown(_exec_dag.build_exec_dag_by_id("s", "reply_t_c1")) == ("ptc_execute", [("report", [])])
    reply = _exec_dag.build_exec_dags_by_id("s", ["reply"])["reply"]
    assert [shown(child) for child in reply["children"]] == [("ptc_execute", [("report", [])])]
