"""Turns of the general ACP engine against a stand-in agent: what it can do is read from what it
offers (reopening, models, thinking levels), its cards, approvals, questions, sign-in and Stop,
the listing, and the agents the person adds by their command."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.runtime.harnesses import HARNESS_IDS, engine_for, is_harness_provider, models, provider_of
from openprogram.runtime.harnesses.acp import agents, client
from tests.component.runtime.harnesses.fake_program import install

FAKE = Path(__file__).with_name("fake_acp_agent.py")
MODEL_OPTION = {"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": "p/one",
                "options": [{"group": "p", "name": "P", "options": [{"value": "p/one", "name": "One"},
                                                                    {"value": "p/two", "name": "Two"}]}]}
OLD_MODELS = {"currentModelId": "one", "availableModels": [{"modelId": "one", "name": "One"},
                                                           {"modelId": "two", "name": "Two"}]}
HELLO = [{"id": "m1", "role": "user", "content": "hello"}, {"id": "m1_reply", "role": "assistant", "content": "hi"}]


@pytest.fixture
def acp(tmp_path, monkeypatch):
    import openprogram.runtime.context.session_database as session_db
    import openprogram.state.store.session.session_store as session_store_module
    from openprogram.state.store.session.session_store import SessionStore

    binary = install(tmp_path / "agent", FAKE)
    log, script = tmp_path / "acp.log", tmp_path / "script.json"
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv("OPENCODE_ACP_BINARY", str(binary))
    monkeypatch.setenv("GROK_ACP_BINARY", str(binary))
    monkeypatch.setenv("FAKE_ACP_LOG", str(log))
    monkeypatch.setenv("FAKE_ACP_SCRIPT", str(script))
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.setattr(client, "_cache_file", lambda agent_id: cache / f"{agent_id}.json")
    monkeypatch.setattr(client, "_pools", {})
    sessions = SessionStore(tmp_path / "sessions")
    sessions.create_session("s1", "main")
    monkeypatch.setattr(session_db, "default_db", lambda: sessions)
    monkeypatch.setattr(session_store_module.shared, "_default_store", sessions)
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.setattr("openprogram.runtime.conversation.session_settings.workdir.runtime_location_for",
                        lambda *_a, **_k: {"workdir": str(workdir)})

    def lines(method=None):
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        return [row for row in rows if row["dir"] == "in" and (method is None or row.get("method") == method)]

    def answers():
        return [row["result"]["outcome"] for row in lines() if row.get("id") == 900 and "result" in row]

    def write(*prompts, **what):
        what.setdefault("capabilities", {"loadSession": True, "promptCapabilities": {"image": True}})
        script.write_text(json.dumps({**what, "prompts": list(prompts)}), encoding="utf-8")

    try:
        yield SimpleNamespace(log=lines, answers=answers, script=write, sessions=sessions, binary=binary)
    finally:
        for pool in client._pools.values():
            pool.close_all()


def _request(text="hello", *, msg="m1", mode="bypass", model="opencode-harness/default", effort=None):
    return SimpleNamespace(session_id="s1", user_msg_id=msg, user_text=text, model_override=model,
                           permission_mode=mode, thinking_effort=effort, attachments=None, branch_id=None,
                           agent_id="main", source="web")


def _run(req, *, history=None, cancel=None, on_event=None):
    frames: list[dict] = []
    blocks: list[dict] = []
    result = engine_for(req.model_override.split("/")[0]).run_turn(
        req=req, history=history or [], on_event=on_event or frames.append,
        cancel_event=cancel or threading.Event(), assistant_msg_id=f"{req.user_msg_id}_reply",
        ordered_blocks_out=blocks, execution_context=None)
    return result, [f["data"]["event"] for f in frames if f["data"].get("type") == "stream_event"], blocks


def _say(text):
    return {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}


def _call(call_id="c1", **fields):
    return {"update": {"sessionUpdate": "tool_call", "toolCallId": call_id, "title": "bash", "kind": "execute", **fields}}


def _change(call_id="c1", **fields):
    return {"update": {"sessionUpdate": "tool_call_update", "toolCallId": call_id, **fields}}


def _text(text):
    return [{"type": "content", "content": {"type": "text", "text": text}}]


# -- sessions ------------------------------------------------------------------

@pytest.mark.parametrize("capabilities,method", [
    ({"loadSession": True, "sessionCapabilities": {"resume": {}}}, "session/resume"),
    ({"loadSession": True}, "session/load"),
])
def test_the_next_turn_reopens_the_session_as_the_agent_offers(acp, capabilities, method):
    acp.script([_say("hi")], [_say("again")], capabilities=capabilities)
    _run(_request())
    (text, _, _), _, _ = _run(_request("more", msg="m2"), history=HELLO)
    assert text == "again"  # without the history a load replays
    assert len(acp.log(method)) == 1 and len(acp.log("session/new")) == 1
    assert acp.log("session/prompt")[1]["params"]["prompt"][0]["text"] == "more"


def test_an_agent_that_keeps_no_sessions_gets_the_conversation_with_the_message(acp):
    acp.script([_say("hi")], [_say("again")], capabilities={})
    _run(_request())
    _run(_request("more", msg="m2"), history=HELLO)
    assert not acp.log("session/load") and not acp.log("session/resume")
    text = acp.log("session/prompt")[1]["params"]["prompt"][0]["text"]
    assert "hello" in text and text.endswith("more")


def test_the_documented_command_starts_each_agent():
    assert {agent.id: (agent.command, agent.args) for agent in agents.BUILT_IN.values()} == {
        "grok": ("grok", ("agent", "stdio")), "opencode": ("opencode", ("acp",)), "pi": ("pi-acp", ()),
        "goose": ("goose", ("acp",)), "copilot": ("copilot", ("--acp",))}


# -- models and thinking levels --------------------------------------------------

def test_the_model_and_level_are_set_through_the_options_the_session_offers(acp):
    acp.script([_say("hi")], session={"configOptions": [MODEL_OPTION]},
               efforts={"p/two": ["low", "high"]})
    _run(_request(model="opencode-harness/p/two", effort="high"))
    assert [(r["params"]["configId"], r["params"]["value"]) for r in acp.log("session/set_config_option")] == [
        ("model", "p/two"), ("effort", "high")]
    kept = {row["id"]: row for row in client.saved_models("opencode")}
    assert kept["p/one"]["default"] and not kept["p/two"]["default"]
    assert (kept["p/one"]["efforts"], kept["p/two"]["efforts"]) == ([], ["low", "high"])
    assert client.read_agent("opencode")["models"] == list(kept.values())


def test_auto_goes_back_to_the_agents_own_level(acp):
    acp.script([_say("hi")], [_say("again")], session={"configOptions": [MODEL_OPTION]}, efforts={"p/one": ["low"]})
    engine = engine_for("opencode-harness")
    turn = engine.turn(req=_request(), history=[], on_event=lambda _e: None, cancel_event=None,
                       assistant_msg_id="x", ordered_blocks_out=None, execution_context=None)
    thinking = {"options": [{"value": "default"}, {"value": "low"}]}
    assert turn._level(thinking, ["low"]) == "default"
    turn.req.thinking_effort = "off"
    assert turn._level(thinking, ["none", "low"]) == "none"


def test_an_agent_with_only_a_model_list_takes_set_model(acp):
    acp.script([_say("hi")], session={"models": OLD_MODELS})
    _run(_request(model="grok-harness/two"))
    [chosen] = acp.log("session/set_model")
    assert chosen["params"]["modelId"] == "two" and not acp.log("session/set_config_option")


# -- cards -----------------------------------------------------------------------

def test_a_card_opens_once_its_arguments_are_known(acp):
    acp.script([_call(status="pending", rawInput={}), _change(status="in_progress", title="List files",
                                                             rawInput={"command": "ls"}, content=_text("a.py")),
                _change(status="completed"), _say("done")])
    (_, _, calls), events, _ = _run(_request())
    assert [e["type"] for e in events] == ["tool_use", "tool_result", "text"]
    assert (events[0]["tool"], json.loads(events[0]["input"])) == ("bash", {"command": "ls"})
    assert calls[0]["result"] == "a.py"  # a later update without content keeps it


def test_a_call_sent_in_one_piece_is_a_finished_card(acp):
    acp.script([_call(status="completed", rawInput={"command": "ls"}, content=_text("a.py"))])
    (_, _, [call]), _, _ = _run(_request())
    assert (call["result"], call["is_error"]) == ("a.py", False)


def test_an_announced_call_that_never_ran_ends_with_the_turn(acp):
    acp.script([_call(status="pending", rawInput={})])
    (_, _, [call]), _, _ = _run(_request())
    assert call["outcome"] == "cancelled"


# -- approvals and questions ------------------------------------------------------

APPROVE = [{"optionId": "yes", "kind": "allow_once", "name": "Allow"},
           {"optionId": "always", "kind": "allow_always", "name": "Always"},
           {"optionId": "no", "kind": "reject_once", "name": "Reject"}]


@pytest.fixture
def person(monkeypatch):
    from openprogram.runtime.permissions.approvals import live
    said = SimpleNamespace(outcome="allow", asked=[], answer=live.LiveAnswer("cancelled"))

    def ask(_owner, **kwargs):
        said.asked.append(kwargs)
        return live.LiveDecision(said.outcome, "once")

    def questions(_owner, cards, **_kwargs):
        said.asked.append(cards)
        return said.answer

    monkeypatch.setattr(live, "ask_live_approval", ask)
    monkeypatch.setattr(live, "ask_live_questions", questions)
    monkeypatch.setattr(live, "live_owner_from", lambda *_a: object())
    return said


@pytest.mark.parametrize("outcome,option", [("allow", "yes"), ("deny", "no")])
def test_the_agents_request_waits_for_the_person(acp, person, outcome, option):
    person.outcome = outcome
    request = {"toolCall": {"toolCallId": "c1", "title": "bash", "kind": "execute",
                            "rawInput": {"command": "ls"}}, "options": APPROVE}
    acp.script([{"permission": request}, _call(status="in_progress", rawInput={"command": "ls"}),
                _change(status="completed", content=_text("a.py"))])
    _, events, _ = _run(_request(mode="ask"))
    assert person.asked[0]["arguments"] == {"command": "ls"}
    assert acp.answers() == [{"outcome": "selected", "optionId": option}]
    assert [e["type"] for e in events] == ["tool_use", "tool_result"]


def test_full_access_approves_without_asking(acp, person):
    acp.script([{"permission": {"toolCall": {"toolCallId": "c1", "title": "bash", "kind": "execute",
                                             "rawInput": {"command": "ls"}}, "options": APPROVE}}])
    _run(_request())
    assert acp.answers() == [{"outcome": "selected", "optionId": "yes"}] and not person.asked


def test_several_one_time_choices_are_a_question(acp, person):
    from openprogram.runtime.permissions.approvals import live
    person.answer = live.LiveAnswer("answered", ["Blue"])
    acp.script([{"permission": {"toolCall": {"toolCallId": "q", "title": "Which colour?"}, "options": [
        {"optionId": "0", "kind": "allow_once", "name": "Red"},
        {"optionId": "1", "kind": "allow_once", "name": "Blue"}]}}])
    _run(_request())
    assert person.asked[0][0]["options"] == ["Red", "Blue"]
    assert acp.answers() == [{"outcome": "selected", "optionId": "1"}]


# -- sign-in, errors and Stop -------------------------------------------------------

def test_a_refused_sign_in_says_which_command_signs_in(acp):
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    acp.script(signed_in=False)
    with pytest.raises(LLMError) as raised:
        _run(_request())
    assert "OpenCode: not signed in. Run `opencode auth login`" in str(raised.value)
    assert raised.value.reason == ErrorReason.AUTHENTICATION
    assert not acp.log("authenticate")


@pytest.mark.parametrize("key,method", [("", "cached_token"), ("test-key", "xai.api_key")])
def test_grok_is_told_which_of_its_own_sign_ins_to_use(acp, monkeypatch, key, method):
    if key:
        monkeypatch.setenv("XAI_API_KEY", key)
    acp.script([_say("hi")], signed_in=False, auth=[{"id": "xai.api_key"}, {"id": "cached_token"}, {"id": "grok.com"}])
    (text, _, _), _, _ = _run(_request(model="grok-harness/default"))
    assert text == "hi"
    assert [row["params"]["methodId"] for row in acp.log("authenticate")] == [method]


def test_stop_cancels_the_prompt_and_keeps_what_came(acp):
    acp.script([_say("partial"), {"wait_cancel": True}])
    cancel = threading.Event()
    (text, usage, _), _, _ = _run(_request(), cancel=cancel,
                                  on_event=lambda frame: "partial" in json.dumps(frame) and cancel.set())
    assert text == "partial" and usage["cancellation"] == "acknowledged"
    assert acp.log("session/cancel")


# -- the listing and the person's own agents ------------------------------------------

def test_the_listing_starts_no_acp_server(acp, monkeypatch):
    monkeypatch.setattr(client, "binary_version", lambda *_a: "2.6.7")
    entry = client.read_agent("opencode")
    assert (entry["installed"], entry["provider"], entry["version"]) == (True, "opencode-harness", "2.6.7")
    assert [m["id"] for m in entry["models"]] == ["default"]
    assert not acp.log()


def test_an_editors_copilot_launcher_is_not_the_cli(tmp_path):
    first, second = tmp_path / "editor", tmp_path / "npm"
    for folder in (first, second):
        folder.mkdir()
        install(folder / "copilot", FAKE)
    found = agents.on_path("copilot", ["relative", str(first), str(second)], lambda path: Path(path).parent == first)
    assert found is not None and Path(found).parent == second


@pytest.mark.parametrize("typed,argv", [
    ("qwen --acp", ["qwen", "--acp"]),
    (r'"C:\Program Files\a b\agent.exe" acp', [r"C:\Program Files\a b\agent.exe", "acp"]),
    (r"C:\tools\agent.exe --name '#1'", [r"C:\tools\agent.exe", "--name", "#1"]),
])
def test_a_typed_command_is_split_as_written(typed, argv):
    assert agents.split_command(typed) == argv


@pytest.fixture
def own_config():
    yield
    for agent_id in list(agents.custom_agents()):
        agents.remove(agent_id)


def test_an_added_agent_runs_a_conversation_until_it_is_removed(acp, own_config):
    agent = agents.add("My Agent", f'"{acp.binary}" serve', {"EXTRA": "1"})
    assert (agent.id, agent.provider) == ("acp-my-agent", "acp-my-agent-harness")
    assert HARNESS_IDS[agent.provider] == agent.id and provider_of(agent.id) == agent.provider
    assert any(row["id"] == agent.id and row["label"] == "My Agent" for row in
               [models.read_harness(agent.id)])
    acp.script([_say("hi")])
    (text, _, _), _, _ = _run(_request(model=f"{agent.provider}/default"))
    assert text == "hi"
    assert acp.log("initialize")[0]["argv"] == ["serve"] and acp.log("initialize")[0]["extra"] == "1"

    assert agents.remove(agent.id) and not agents.remove(agent.id)
    assert not is_harness_provider(agent.provider) and agent.id not in models._READERS


def test_the_route_shows_no_value_of_an_environment_variable(own_config):
    from openprogram.interfaces.server.routes.execution import harnesses as route
    status, added = route.add_agent({"name": "Qwen", "command": "qwen --acp", "env": {"KEY": "secret-value"}})
    assert status == 200 and added["env"] == ["KEY"]
    assert "secret-value" not in json.dumps(route.added_agents())
    assert route.add_agent({"name": "Qwen", "command": '"open'})[1]["code"] == "bad_command"
    assert route.add_agent({"name": "", "command": "x"})[1]["code"] == "bad_name"
    assert route.add_agent({"name": "Q", "command": "x", "env": {"a b": "1"}})[1]["code"] == "bad_env"
    assert route.remove_agent("codex")[0] == 404
