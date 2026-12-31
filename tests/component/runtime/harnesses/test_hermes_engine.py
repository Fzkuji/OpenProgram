"""A Hermes turn against a stand-in ``hermes acp`` that keeps its sessions in a ``state.db`` as the
real one: a new session, a saved one loaded, cards, approvals, Stop, the turns it ran kept as its
own, and a listing that starts no process."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.runtime.permissions.authority import local_owner_authority
from tests.component.runtime.harnesses.fake_program import install

FAKE = Path(__file__).with_name("fake_hermes_acp.py")
SAVED = "20261126_101500_ab12cd"


@pytest.fixture
def hermes(tmp_path, monkeypatch):
    from openprogram.runtime.harnesses.hermes import client
    from openprogram.runtime.harnesses import models
    from openprogram.runtime.harnesses.codex.client import ProcessPool
    import openprogram.runtime.context.session_database as session_db
    import openprogram.state.store.session.session_store as session_store_module
    from openprogram.state.store.session.session_store import SessionStore

    binary = install(tmp_path / "hermes", FAKE)
    log = tmp_path / "hermes.log"
    scenario = tmp_path / "scenario.json"
    home = tmp_path / ".hermes"
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("HERMES_BINARY", str(binary))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("FAKE_HERMES_LOG", str(log))
    monkeypatch.setenv("FAKE_HERMES_SCENARIO", str(scenario))
    monkeypatch.delenv("FAKE_HERMES_NO_IMAGES", raising=False)
    monkeypatch.setattr(client, "_cache_file", lambda name: state / name)
    monkeypatch.setattr(models, "_seen_options", {})
    pool = ProcessPool(starter=client.start_acp_server, idle_seconds=0)
    monkeypatch.setattr(client, "_pool", pool)
    sessions = SessionStore(tmp_path / "sessions")
    sessions.create_session("s1", "main")
    monkeypatch.setattr(session_db, "default_db", lambda: sessions)
    monkeypatch.setattr(session_store_module.shared, "_default_store", sessions)
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.setattr(
        "openprogram.runtime.conversation.session_settings.workdir.runtime_location_for",
        lambda *_a, **_k: {"workdir": str(workdir)},
    )

    def lines(direction=None, method=None):
        if not log.exists():
            return []
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        return [row for row in rows if (direction is None or row["dir"] == direction)
                and (method is None or row.get("method") == method)]

    harness = SimpleNamespace(log=lines, sessions=sessions, pool=pool, workdir=workdir, home=home,
                              client=client, state=state)
    harness.script = lambda prompts: scenario.write_text(json.dumps(prompts))
    try:
        yield harness
    finally:
        pool.close_all()


def _request(text="hello", *, msg="m1", mode="bypass", model="hermes-harness/nous:hermes-4-405b", attachments=None):
    return SimpleNamespace(
        **local_owner_authority(),
        session_id="s1", user_msg_id=msg, user_text=text, model_override=model,
        permission_mode=mode, thinking_effort="high", attachments=attachments, branch_id=None,
        agent_id="main", source="cli",
    )


def _run(req, *, history=None, cancel=None, context=None):
    from openprogram.runtime.harnesses.hermes.engine import HermesEngine

    frames: list[dict] = []
    blocks: list[dict] = []
    result = HermesEngine().run_turn(
        req=req, history=history or [], on_event=frames.append, cancel_event=cancel or threading.Event(),
        assistant_msg_id=f"{req.user_msg_id}_reply", ordered_blocks_out=blocks, execution_context=context,
    )
    return result, frames, blocks


def _events(frames):
    return [f["data"]["event"] for f in frames if f["data"].get("type") == "stream_event"]


def _chunk(kind, text):
    return {"update": {"sessionUpdate": kind, "content": {"type": "text", "text": text}}}


# As Hermes's build_tool_start / build_tool_complete send a terminal call.
CALL = {"update": {"sessionUpdate": "tool_call", "toolCallId": "tc-1", "title": "terminal: ls", "kind": "execute",
                   "status": "pending", "content": [{"type": "content", "content": {"type": "text", "text": "$ ls"}}],
                   "locations": []}}
DONE = {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "tc-1", "kind": "execute", "status": "completed",
                   "content": [{"type": "content", "content": {"type": "text", "text": "a.py"}}]}}
STREAM = [
    _chunk("agent_thought_chunk", "use ls"),
    CALL,
    DONE,
    {"update": {"sessionUpdate": "usage_update", "used": 1230, "size": 200000}},
    _chunk("agent_message_chunk", "There is a.py."),
]


def _records(hermes):
    return (hermes.sessions.get_session("s1").get("harness_threads") or {}).get("hermes-harness") or {}


def _turn_ids(hermes, session_id):
    """The turn ids the app sync reads for the Hermes conversation ``session_id``."""
    from openprogram.state.store.session.external_import import hermes as store
    [conversation] = [c for c in store.conversations([hermes.home]) if c.id == session_id]
    return [t.turn_id for t in store.parse(conversation).turns]


def _saved_session(hermes):
    """A conversation had in Hermes's terminal, as its store keeps it."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("fake_hermes_acp", FAKE)
    fake = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fake)
    hermes.home.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(hermes.home / "state.db")
    con.executescript(fake.SCHEMA)
    at = time.time() - 600
    con.execute("INSERT INTO sessions (id, source, model, started_at, cwd) VALUES (?, 'cli', 'x', ?, '/work/app')",
                (SAVED, at))
    con.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, 'user', 'what is 2+2', ?)",
                (SAVED, at))
    con.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, 'assistant', '4', ?)",
                (SAVED, at + 1))
    con.commit()
    con.close()


def test_a_new_chat_starts_a_hermes_session_and_keeps_its_turn_as_its_own(hermes):
    hermes.script([STREAM])
    (text, usage, calls), frames, blocks = _run(_request())

    assert text == "There is a.py."
    events = _events(frames)
    assert any(e["type"] == "thinking" and "use ls" in e["text"] for e in events)
    [use] = [e for e in events if e["type"] == "tool_use"]
    assert (use["tool"], json.loads(use["input"])) == ("terminal: ls", {"input": "$ ls"})
    [result] = [e for e in events if e["type"] == "tool_result"]
    assert (result["result"], result["outcome"]) == ("a.py", "completed")
    assert [b["type"] for b in blocks] == ["thinking", "tool", "text"]
    assert calls[0]["tool_call_id"] == "tc-1"
    assert (usage["input_tokens"], usage["output_tokens"], usage["cache_read_tokens"]) == (1200, 30, 800)
    assert usage["context_tokens"] == 1230

    [start] = hermes.log("in", "initialize")
    assert start["argv"] == ["acp"]
    [new] = hermes.log("in", "session/new")
    assert new["params"] == {"cwd": str(hermes.workdir), "mcpServers": []}
    [chosen] = hermes.log("in", "session/set_model")
    assert chosen["params"]["modelId"] == "nous:hermes-4-405b"
    [record] = _records(hermes).values()
    assert record["seen"] == "m1_reply" and record["cwd"] == str(hermes.workdir)
    # The app sync reads the same turn from Hermes's store: it is the engine's own.
    assert record["own_turns"] and record["own_turns"] == _turn_ids(hermes, record["thread_id"])
    assert not hermes.pool._entries  # the process ends with its turn
    assert json.loads((hermes.state / "models.json").read_text())  # its models are kept


def test_a_conversation_synced_from_hermes_goes_on_in_its_session(hermes):
    from openprogram.runtime.harnesses import handoff
    _saved_session(hermes)
    handoff.write_record(hermes.sessions, "s1", "hermes-harness", "main",
                         {"thread_id": SAVED, "seen": "n1", "shared": True, "at": 1, "cwd": "/work/app"})
    hermes.script([[_chunk("agent_message_chunk", "8")]])
    history = [{"id": "n0", "role": "user", "content": "what is 2+2"}, {"id": "n1", "role": "assistant", "content": "4"}]
    (text, _, _), frames, _ = _run(_request("and 4+4?", model="hermes-harness/default"), history=history)

    assert text == "8"
    assert "old" not in json.dumps(_events(frames))  # the history it streams back is not the reply
    [load] = hermes.log("in", "session/load")
    assert load["params"] == {"sessionId": SAVED, "cwd": "/work/app", "mcpServers": []}
    assert not hermes.log("in", "session/new") and not hermes.log("in", "session/set_model")
    [prompt] = hermes.log("in", "session/prompt")
    assert prompt["params"]["sessionId"] == SAVED
    assert prompt["params"]["prompt"] == [{"type": "text", "text": "and 4+4?"}]  # nothing it missed
    [record] = _records(hermes).values()
    first, second = _turn_ids(hermes, SAVED)
    assert record["own_turns"] == [second] and first != second


def test_a_message_waits_for_the_turn_a_terminal_has_running(hermes, monkeypatch):
    """One left open by a terminal that is gone is not waited for."""
    from openprogram.models.gateway.agents import running
    from openprogram.runtime.harnesses import handoff, turn
    _saved_session(hermes)

    def write(role, content):
        with sqlite3.connect(hermes.home / "state.db") as con:
            con.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
                        (SAVED, role, content, time.time()))

    write("user", "asked in the terminal")
    handoff.write_record(hermes.sessions, "s1", "hermes-harness", "main", {"thread_id": SAVED, "shared": True, "at": 1})
    monkeypatch.setattr(turn, "APP_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(turn, "APP_SYNCED_SECONDS", 0.0)
    looked = []

    def list_running(_pattern):
        assert not hermes.log("in", "session/prompt")
        looked.append(1)
        if len(looked) == 3:
            write("assistant", "done there")
        return [(5.0, "/usr/bin/python3 /opt/bin/hermes chat")]

    monkeypatch.setattr(running, "list_running", list_running)
    hermes.script([[_chunk("agent_message_chunk", "8")], [_chunk("agent_message_chunk", "9")]])
    assert _run(_request("and 4+4?"))[0][0] == "8" and len(looked) == 3
    [record] = _records(hermes).values()
    assert record["own_turns"] == _turn_ids(hermes, SAVED)[-1:]

    write("user", "asked again")
    monkeypatch.setattr(running, "list_running", lambda _pattern: [(5.0, "/opt/bin/hermes acp")])
    assert _run(_request("and 5+4?", msg="m2"))[0][0] == "9"


def test_a_session_hermes_does_not_have_starts_another_with_a_handoff(hermes):
    from openprogram.runtime.harnesses import handoff
    handoff.write_record(hermes.sessions, "s1", "hermes-harness", "main",
                         {"thread_id": "gone", "seen": "n1", "shared": True, "at": 1})
    hermes.script([[_chunk("agent_message_chunk", "hi")]])
    _run(_request("next"), history=[{"id": "n0", "role": "user", "content": "what is 2+2"},
                                    {"id": "n1", "role": "assistant", "content": "4"}])
    assert hermes.log("in", "session/load") and hermes.log("in", "session/new")
    [prompt] = hermes.log("in", "session/prompt")
    assert "what is 2+2" in prompt["params"]["prompt"][0]["text"]
    [record] = _records(hermes).values()
    assert record["thread_id"] != "gone"


@pytest.mark.parametrize("outcome,option", [("allow", "allow_once"), ("deny", "deny")])
def test_a_dangerous_command_waits_for_the_person_in_ask_mode(hermes, monkeypatch, outcome, option):
    from openprogram.runtime.permissions.approvals import live
    asked = []

    def ask(owner, **kwargs):
        asked.append(kwargs)
        return live.LiveDecision(outcome, "once")

    monkeypatch.setattr(live, "ask_live_approval", ask)
    monkeypatch.setattr(live, "live_owner_from", lambda *_a: object())
    hermes.script([[CALL, {"permission": "rm -rf build"}, DONE]])
    (_, _, calls), frames, _ = _run(_request(mode="ask"))
    assert asked[0]["tool"] == "rm -rf build" and asked[0]["judged"][0] == "bash"
    assert asked[0]["arguments"]["command"] == "rm -rf build"
    [answer] = [row for row in hermes.log("in") if "result" in row and row.get("id", 0) >= 900]
    assert answer["result"]["outcome"]["optionId"] == option
    # Hermes's own check opens no card: the terminal call is the only one.
    assert [e["type"] for e in _events(frames)] == ["tool_use", "tool_result"]
    assert [c["tool_call_id"] for c in calls] == ["tc-1"]


def test_full_access_allows_without_asking(hermes):
    hermes.script([[CALL, {"permission": "rm -rf build"}, DONE]])
    _run(_request(mode="bypass"))
    [answer] = [row for row in hermes.log("in") if "result" in row and row.get("id", 0) >= 900]
    assert answer["result"]["outcome"]["optionId"] == "allow_once"


def test_stop_cancels_the_prompt_and_keeps_what_came(hermes):
    from openprogram.runtime.harnesses.hermes.engine import HermesEngine
    cancel = threading.Event()
    stopped: list[float] = []
    hermes.script([[_chunk("agent_message_chunk", "partial"), {"wait_cancel": True}]])

    def on_event(frame):
        if not cancel.is_set() and "partial" in json.dumps(frame):
            stopped.append(time.monotonic())
            cancel.set()

    req = _request()
    text, _, _ = HermesEngine().run_turn(
        req=req, history=[], on_event=on_event, cancel_event=cancel,
        assistant_msg_id=f"{req.user_msg_id}_reply", ordered_blocks_out=[], execution_context=None)
    assert text == "partial" and time.monotonic() - stopped[0] < 5
    assert hermes.log("in", "session/cancel")
    [record] = _records(hermes).values()
    assert record["own_turns"] and record["own_turns"] == _turn_ids(hermes, record["thread_id"])


def test_a_failed_prompt_is_the_providers_error_and_the_session_keeps_the_message(hermes):
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    hermes.script([[{"error": "Rate limit exceeded"}], [_chunk("agent_message_chunk", "ok")]])
    with pytest.raises(LLMError) as raised:
        _run(_request())
    assert "Hermes: Rate limit exceeded" in str(raised.value)
    assert raised.value.reason == ErrorReason.RATE_LIMIT
    [record] = _records(hermes).values()
    assert record["own_turns"] and record["own_turns"] == _turn_ids(hermes, record["thread_id"])
    # The next turn does not hand over the message the session already holds.
    _run(_request("again", msg="m2"), history=[{"id": "m1", "role": "user", "content": "hello"}])
    prompts = hermes.log("in", "session/prompt")
    assert prompts[1]["params"]["prompt"][0]["text"] == "again"


def test_images_go_with_the_prompt_or_are_named_as_left_out(hermes, monkeypatch):
    image = [{"type": "image", "data": "aGk=", "media_type": "image/png"}]
    hermes.script([[_chunk("agent_message_chunk", "a")], [_chunk("agent_message_chunk", "b")]])
    _run(_request("look", attachments=image))
    monkeypatch.setenv("FAKE_HERMES_NO_IMAGES", "1")
    hermes.sessions.update_session("s1", harness_threads={})
    _run(_request("look", msg="m2", attachments=image))
    first, second = (p["params"]["prompt"] for p in hermes.log("in", "session/prompt"))
    assert first == [{"type": "text", "text": "look"}, {"type": "image", "data": "aGk=", "mimeType": "image/png"}]
    assert second == [{"type": "text", "text": "look\n\n[1 attached image could not be passed on to Hermes.]"}]


def test_the_listing_starts_no_process(hermes):
    entry = hermes.client.read_hermes()
    assert (entry["installed"], entry["provider"], entry["signedIn"]) == (True, "hermes-harness", False)
    assert [m["id"] for m in entry["models"]] == ["default"]  # Hermes's own choice
    assert not hermes.log("in", "initialize")

    # Once a turn has seen its models, they are listed, after a restart too.
    hermes.client.save_options(hermes.client.options_of({"models": {
        "availableModels": [{"modelId": "openrouter:z-ai/glm-5.1", "name": "GLM 5.1"}],
        "currentModelId": "openrouter:z-ai/glm-5.1"}}))
    hermes.home.mkdir(parents=True, exist_ok=True)
    (hermes.home / "config.yaml").write_text("model: {}\n")
    entry = hermes.client.read_hermes()
    assert entry["signedIn"] is True
    assert [(m["id"], m["default"], m["efforts"]) for m in entry["models"]] == [("openrouter:z-ai/glm-5.1", True, [])]
    assert not hermes.log("in", "initialize")


def test_not_installed(monkeypatch, tmp_path):
    from openprogram.runtime.harnesses.hermes import client
    monkeypatch.setenv("HERMES_BINARY", str(tmp_path / "missing"))
    assert client.binary_path() is None
    assert client.read_hermes()["installed"] is False
