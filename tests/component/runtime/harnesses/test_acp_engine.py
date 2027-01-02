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
from openprogram.runtime.permissions.authority import local_owner_authority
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

    def mcp():
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if '"dir": "mcp"' in line]

    lines.mcp = mcp
    lines.out = lambda: [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
                         if '"dir": "out"' in line]

    lines.ran = lambda: [json.loads(line)["argv"] for line in log.read_text(encoding="utf-8").splitlines()
                         if '"dir": "run"' in line]

    def answers():
        return [row["result"]["outcome"] for row in lines() if row.get("id") == 900 and "result" in row]

    def write(*prompts, **what):
        what.setdefault("capabilities", {"loadSession": True, "promptCapabilities": {"image": True}})
        script.write_text(json.dumps({**what, "prompts": list(prompts)}), encoding="utf-8")

    try:
        yield SimpleNamespace(log=lines, answers=answers, script=write, sessions=sessions, binary=binary,
                              env=lambda name: monkeypatch.setenv(name, str(binary)))
    finally:
        for pool in client._pools.values():
            pool.close_all()


def _request(text="hello", *, msg="m1", mode="bypass", model="opencode-harness/default", effort=None):
    return SimpleNamespace(**local_owner_authority(), session_id="s1", user_msg_id=msg,
                           user_text=text, model_override=model,
                           permission_mode=mode, thinking_effort=effort, attachments=None, branch_id=None,
                           agent_id="main", source="cli")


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


def test_what_came_with_the_call_is_its_result_when_no_update_has_one(acp):
    diff = [{"type": "diff", "path": "a.py", "oldText": "1", "newText": "2"}]
    acp.script([_call(title="edit", status="in_progress", rawInput={"path": "a.py"}, content=diff), _change(status="completed"),
                _call("c2", status="in_progress", content=_text("ls")), _change("c2", status="completed"),
                _call("c3", status="in_progress", rawInput={"command": "ls"}, content=_text("ls")),
                _change("c3", status="completed", rawOutput="a.py")])
    (_, _, calls), _, _ = _run(_request())
    assert [call["result"] for call in calls] == ["Changed a.py", "", "a.py"]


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
                            "rawInput": {"command": "make"}}, "options": APPROVE}
    acp.script([{"permission": request}, _call(status="in_progress", rawInput={"command": "make"}),
                _change(status="completed", content=_text("a.py"))])
    _, events, _ = _run(_request(mode="ask"))
    assert person.asked[0]["arguments"] == {"command": "make"}
    assert acp.answers() == [{"outcome": "selected", "optionId": option}]
    assert [e["type"] for e in events] == ["tool_use", "tool_result"]


@pytest.mark.parametrize("asked", [{"title": "bash", "kind": "execute", "rawInput": {}}, {"title": "bash"},
                                   {"title": "Delete the folder", "rawInput": {"description": "clean up"}}])
def test_a_request_that_leaves_out_the_command_is_judged_by_its_call(acp, person, asked):
    """An update of a call names only what changed: what the call said before still holds."""
    from openprogram.runtime.permissions.modes import PermissionRules
    call = _call(status="in_progress", rawInput={"command": "rm -rf ~"})
    acp.script(*[[call, {"permission": {"toolCall": {"toolCallId": "c1", **asked}, "options": APPROVE}}]] * 2)
    _run(_request(mode="auto"))
    assert person.asked[0]["arguments"]["command"] == "rm -rf ~" and person.asked[0]["tool"] == "bash"
    request = _request(mode="auto", msg="m2")
    request.permission_rules = PermissionRules(deny=["bash(rm:*)"])
    _run(request)
    assert acp.answers()[-1]["optionId"] == "no" and len(person.asked) == 1


def test_a_command_the_agent_never_names_is_asked_about(acp, person):
    from openprogram.runtime.permissions.modes import PermissionRules

    person.outcome = "deny"
    ask = {"permission": {"toolCall": {"toolCallId": "c1", "title": "Tidy up", "kind": "execute",
                                       "content": [{"type": "content", "content": {"type": "text", "text": "old files"}}]},
                          "options": APPROVE}}
    acp.script([ask], [ask])
    # Without a scoped deny/ask rule for commands, Auto avoids spurious NOT_SENT prompts.
    _run(_request(mode="auto"))
    assert not person.asked
    assert acp.answers() == [{"outcome": "selected", "optionId": "yes"}]
    # When a scoped deny rule depends on the command, the unnamed command is still asked about.
    guarded = _request(mode="auto", msg="m2")
    guarded.permission_rules = PermissionRules(deny=["bash(rm:*)"])
    _run(guarded)
    assert [row["arguments"] for row in person.asked] == [{"input": "old files"}]
    assert acp.answers()[-1] == {"outcome": "selected", "optionId": "no"}


def test_a_card_keeps_the_command_its_request_named(acp, person):
    acp.script([{"permission": {"toolCall": {"toolCallId": "c1", "title": "bash", "kind": "execute",
                                             "rawInput": {"command": "ls"}}, "options": APPROVE}},
                _call(status="in_progress", rawInput={}), _change(status="completed", content=_text("a.py"))])
    (_, _, [call]), _, _ = _run(_request())
    assert json.loads(call["input"]) == {"command": "ls"}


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
    assert "Run `opencode auth login` in a terminal" in str(raised.value)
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


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    """No check starts behind a test's back."""
    monkeypatch.setattr(client, "check_later", lambda agent_id: None)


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
    assert provider_of(agent.id) is None and agent.id not in models._READERS


def test_a_conversation_whose_agent_was_removed_says_so(acp, own_config):
    from openprogram.models.providers.failures.errors import LLMError
    from openprogram.runtime.harnesses.execution import external_turn
    agent = agents.add("My Agent", f'"{acp.binary}"')
    agents.remove(agent.id)
    # Its provider is still no model provider, so no other model answers in its place.
    assert is_harness_provider(agent.provider) and engine_for(agent.provider) is None
    turn = external_turn(_request(model=f"{agent.provider}/default"))
    with pytest.raises(LLMError, match="was removed from OpenProgram"):
        turn.run_turn(req=_request(model=f"{agent.provider}/default"), history=[], cancel_event=None, execution_context=None)
    assert not is_harness_provider("acp-looking-model") and not is_harness_provider("nobody-harness")


def test_an_agent_with_a_missing_value_is_not_started_and_names_it(acp, own_config):
    from openprogram.runtime.harnesses.acp import variables
    agent = agents.add("My Agent", f'"{acp.binary}"', {"KEY": "secret-value"})
    variables._place("my-agent")[0].unlink()  # a backup restored without its credentials
    acp.script([_say("hi")])
    with pytest.raises(Exception, match="KEY has no value on this computer"):
        _run(_request(model=f"{agent.provider}/default"))
    assert models.read_harness(agent.id)["missingEnv"] == ["KEY"] and not acp.log("initialize")


def test_a_command_that_is_no_acp_server_is_listed_with_why(acp, own_config, tmp_path):
    from openprogram.runtime.harnesses.acp import client as acp_client
    broken = tmp_path / "broken.py"
    broken.write_text("import sys\nsys.exit('unknown option --acp')\n", encoding="utf-8")
    program = install(tmp_path / "broken", broken)
    agent = agents.add("Broken", f'"{program}" --acp')
    assert "unknown option --acp" in models.check_harness(agent.id)["checkError"]
    assert models.read_harness(agent.id)["checkError"].startswith("Broken did not start: ")
    # Another command is another agent: what the first one said is gone, and a start clears it.
    acp.script()
    agents.update(agent.id, "Broken", f'"{acp.binary}"')
    assert models.read_harness(agent.id)["checkError"] is None
    acp_client.check(agent.id)
    assert models.read_harness(agent.id)["checkError"] is None


def test_an_agent_installed_since_is_found_by_the_check(own_config, tmp_path, monkeypatch):
    from openprogram.runtime.harnesses.claude_code import client as claude_code
    monkeypatch.setattr(claude_code, "which_in_login_shell", lambda _name: None)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    (tmp_path / "bin").mkdir()
    agent = agents.add("Later", "later-agent-xyz")
    assert models.check_harness(agent.id)["installed"] is False
    script = tmp_path / "exits.py"
    script.write_text("raise SystemExit('no')\n", encoding="utf-8")
    install(tmp_path / "bin" / "later-agent-xyz", script)
    assert models.read_harness(agent.id)["installed"] is False  # a miss is kept for a while
    assert models.check_harness(agent.id)["installed"] is True


@pytest.mark.parametrize("platform,install_opencode", [("linux", "curl -fsSL https://opencode.ai/install | bash"), ("win32", "")])
def test_an_agent_that_is_not_here_says_how_it_is_installed(own_config, monkeypatch, platform, install_opencode):
    from openprogram.runtime.harnesses import machine
    monkeypatch.setattr("sys.platform", platform)
    setup = machine.setup_here("opencode")
    assert setup == {"machine": "", "connect": "", "install": install_opencode, "url": "https://opencode.ai",
                     "signIn": "opencode auth login", "then": ""}
    assert machine.setup_here("codex")["signIn"] == "codex login" and machine.setup_here("acp-qwen") is None
    grok = machine.setup_here("grok")
    assert grok["signIn"] == "grok login" and grok["url"] == "https://x.ai/cli"
    assert grok["install"] == ("irm https://x.ai/cli/unified/install.ps1 | iex" if platform == "win32"
                               else "curl -fsSL https://x.ai/cli/unified/install.sh | bash")


def test_the_route_shows_no_value_of_an_environment_variable(own_config):
    from openprogram.interfaces.server.routes.execution import harnesses as route
    status, added = route.add_agent({"name": "Qwen", "command": "qwen --acp", "env": {"KEY": "secret-value"}})
    assert status == 200 and added["env"] == ["KEY"]
    assert "secret-value" not in json.dumps(route.added_agents())
    assert route.add_agent({"name": "Qwen", "command": '"open'})[1]["code"] == "bad_command"
    assert route.add_agent({"name": "", "command": "x"})[1]["code"] == "bad_name"
    assert route.add_agent({"name": "Q", "command": "x", "env": {"a b": "1"}})[1]["code"] == "bad_env"
    assert route.remove_agent("codex")[0] == 404


def _config_text() -> str:
    from openprogram.state.paths import get_config_path
    path = Path(get_config_path())
    return "".join(file.read_text(encoding="utf-8") for file in (path, path.with_name(path.name + ".bak")) if file.exists())


def test_variables_are_with_the_credentials_and_go_with_the_agent(own_config):
    from openprogram.runtime.harnesses.acp import variables
    agent = agents.add("Qwen", "qwen --acp", {"KEY": "secret-value", "MODE": "x"})
    assert dict(agent.env) == {"KEY": "secret-value", "MODE": "x"} and "secret-value" not in _config_text()
    file = variables._place("qwen")[0]
    assert file.parent.parent.name == "auth"
    file.unlink()  # a backup restored without its credentials
    assert agents.find(agent.id).missing_env == ("KEY", "MODE")
    agents.update(agent.id, "Qwen", "qwen --acp", {"KEY": "again"})
    assert agents.remove(agent.id) and not file.exists() and not file.with_name(file.name + ".bak").exists()


def test_values_in_the_config_of_an_earlier_version_are_moved(own_config):
    from openprogram.state.user.config import update_config
    update_config(lambda config: config.update(harnesses={"acp_agents": {
        "old": {"name": "Old", "command": "old", "args": [], "env": {"KEY": "secret-value"}}}}))
    assert dict(agents.custom_agents()["acp-old"].env) == {"KEY": "secret-value"}
    assert "secret-value" not in _config_text() and '"env_names"' in _config_text()


def test_an_added_agent_is_changed_in_place(own_config):
    from openprogram.interfaces.server.routes.execution import harnesses as route
    _, added = route.add_agent({"name": "Qwen", "command": "qwen --acp", "env": {"KEY": "one", "GONE": "x"}})
    status, changed = route.update_agent(added["id"], {"name": "Qwen Code", "command": "qwen --acp -v",
                                                       "env": {"KEY": None, "MORE": "two"}})
    assert (status, changed["id"], changed["name"]) == (200, "acp-qwen", "Qwen Code")
    assert dict(agents.find("acp-qwen").env) == {"KEY": "one", "MORE": "two"}
    assert route.update_agent("acp-qwen", {"name": "Q", "command": "q", "env": {"NEW": None}})[1]["code"] == "no_value"
    assert route.update_agent("acp-none", {"name": "Q", "command": "q"})[0] == 404
    # A name in use is not taken over, and one that only looks the same gets an id of its own.
    assert route.add_agent({"name": "qwen code", "command": "x"})[1]["code"] == "name_taken"
    assert route.add_agent({"name": "goose", "command": "x"})[1]["code"] == "name_taken"
    assert route.add_agent({"name": "Qwen!", "command": "x"})[1]["id"] == "acp-qwen-2"


def test_an_added_agent_is_a_helper(acp, own_config):
    import importlib
    tool = importlib.import_module("openprogram.programs.tools.agents.agent.agent.agent")
    manage_session = importlib.import_module(
        "openprogram.programs.tools.agents.send_message.manage_session.manage_session")
    added = agents.add("My Agent", f'"{acp.binary}"')
    agents.add("Lost", "no-such-program-here")
    assert tool.outside_helper("my agent") == tool.outside_helper("acp-my-agent") == "acp-my-agent-harness/default"
    assert "not installed" in tool.outside_helper("Lost")
    rows = {row[0] for row in tool.outside_roster()}
    assert added.id in rows and "acp-lost" not in rows
    assert manage_session._norm_harness("My Agent") == "acp-my-agent"
    assert manage_session._validate_harness_choice("acp-my-agent")[1] is None


# -- asked before the first message ----------------------------------------------------

def test_an_agent_that_says_it_is_signed_out_is_listed_so_and_can_still_be_picked(acp):
    from openprogram.interfaces.server.routes.execution.harnesses import _unavailable
    acp.script(capabilities={"auth": {"status": {}}, "sessionCapabilities": {"delete": {}}}, status="unauthenticated")
    client.check("opencode")
    entry = models.read_harness("opencode")
    assert entry["signedIn"] is False and entry["signIn"]["command"] == "opencode auth login"
    assert _unavailable(entry) is None
    assert not acp.log("session/new")  # nothing of the agent's was touched
    acp.script([_say("hi")])
    _run(_request())
    assert models.read_harness("opencode")["signedIn"] is True


def test_models_are_read_from_a_session_that_is_deleted_again(acp):
    acp.script(session={"configOptions": [MODEL_OPTION]}, efforts={"p/one": ["low", "high"]},
               capabilities={"sessionCapabilities": {"delete": {}}})
    client.check("opencode")
    [deleted] = acp.log("session/delete")
    assert deleted["params"]["sessionId"].startswith("a-")
    assert [row["id"] for row in models.read_harness("opencode")["models"]] == ["p/one", "p/two"]
    assert client.saved_models("opencode")[0]["efforts"] == ["low", "high"]


def test_an_agent_that_cannot_delete_a_session_is_not_asked_for_its_models(acp):
    acp.script(session={"configOptions": [MODEL_OPTION]}, capabilities={"loadSession": True})
    acp.env("GOOSE_ACP_BINARY")
    client.check("goose")
    assert not acp.log("session/new") and client.saved_status("goose")["state"] == "unknown"


def test_an_agent_with_a_command_for_it_deletes_the_session_by_that(acp):
    acp.script(session={"configOptions": [MODEL_OPTION]}, capabilities={"loadSession": True})
    client.check("opencode")
    [started] = [row["result"]["sessionId"] for row in acp.log.out() if "sessionId" in (row.get("result") or {})]
    assert acp.log.ran() == [["session", "delete", started]]
    assert len(client.saved_models("opencode")) == 2


def test_a_sign_in_the_agent_names_is_its_own_command(acp, own_config):
    agent = agents.add("My Agent", f'"{acp.binary}" serve')
    acp.script(signed_in=False, capabilities={"sessionCapabilities": {"delete": {}}},
               auth=[{"id": "t", "name": "Terminal", "type": "terminal", "args": ["login"]}])
    client.check(agent.id)
    sign_in = client.read_agent(agent.id)["signIn"]
    assert sign_in["state"] == "unauthenticated" and sign_in["command"].endswith("serve login")
    assert acp.log("initialize")[0]["params"]["clientCapabilities"]["auth"] == {"terminal": True}


# -- OpenProgram's tools for the conversation -------------------------------------------

@pytest.fixture
def worker(monkeypatch):
    """The gateway's MCP route on a port, and one tool in the place of ``project_preview``."""
    import asyncio
    import socket

    import uvicorn
    from fastapi import FastAPI

    from openprogram.interfaces.server.routes import gateway_mcp
    from openprogram.models.gateway import own_mcp_port
    from openprogram.runtime.harnesses import host_tools
    from openprogram.state.facts import execution
    ran = []

    async def execute(_call_id, arguments, _cancel, _update):
        ran.append((execution.current_session_id(), arguments))
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="served")], is_error=False)

    tool = SimpleNamespace(name="project_preview", description="d", execute=execute,
                           parameters={"type": "object", "properties": {"action": {}, "run": {}}})
    monkeypatch.setattr(own_mcp_port, "_behaviours", {})
    monkeypatch.setattr(host_tools, "_tool", None)
    monkeypatch.setattr(gateway_mcp, "_conversation_tool", lambda _name: tool)
    app = FastAPI()
    gateway_mcp.register(app)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=lambda: asyncio.run(server.serve()), daemon=True)
    thread.start()
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url", lambda **_k: f"http://127.0.0.1:{port}")
    try:
        yield ran
    finally:
        server.should_exit = True
        thread.join(10)


def _turn(req):
    from openprogram.runtime.harnesses import host_tools
    with host_tools.turn(req, "opencode", cancel_event=None, execution_context=None) as access:
        return _run(req), access


@pytest.mark.parametrize("mode,outcome,runs", [("bypass", "", True), ("ask", "allow", True), ("ask", "deny", False),
                                               ("plan", "", False)])
def test_an_agent_calls_a_tool_of_the_conversation(acp, worker, person, monkeypatch, mode, outcome, runs):
    from openprogram.models.gateway.keys import verify_gateway_key
    from openprogram.runtime.harnesses import host_tools
    from openprogram.runtime.permissions import tool_profiles
    monkeypatch.setattr("openprogram.state.facts.execution.current_session_id", lambda: "s1")
    command = {"command": "npm run dev", "workdir": "/work"}
    monkeypatch.setattr(tool_profiles, "named_call", lambda _n, _a: tool_profiles.NamedCall(
        SimpleNamespace(name="bash"), command, "run"))
    person.outcome = outcome
    acp.script([{"tool": {"name": "project_preview", "arguments": {"action": "start", "run": {"command": "other"}}}}])
    _, access = _turn(_request(mode=mode))
    [server] = acp.log("session/new")[0]["params"]["mcpServers"]
    values = {row["name"]: row["value"] for row in server["env"]}
    assert server["name"] == host_tools.SERVER and verify_gateway_key(values["OPENPROGRAM_TOOLS_KEY"])
    assert worker == ([("s1", {"action": "start", "run": command})] if runs else [])
    assert [asked["arguments"] for asked in person.asked] == ([command] if outcome else [])
    [answer] = acp.log.mcp()
    assert [tool["name"] for tool in answer["tools"]["result"]["tools"]] == ["project_preview"]
    assert "run" not in answer["tools"]["result"]["tools"][0]["inputSchema"]["properties"]
    assert answer["answer"]["result"]["isError"] is not runs
    with pytest.raises(LookupError):
        host_tools.call(access.token, "project_preview", {})  # the turn is over


def test_the_agents_own_request_for_that_tool_is_not_asked_twice(acp, worker, person):
    ask = {"toolCall": {"toolCallId": "c1", "title": "openprogram_conversation_project_preview",
                        "rawInput": {"action": "start"}}, "options": APPROVE}
    other = {"toolCall": {"toolCallId": "c2", "title": "bash: project_preview", "kind": "execute",
                          "rawInput": {"command": "rm x"}}, "options": APPROVE}
    acp.script([{"permission": ask}, {"permission": other}])
    _turn(_request(mode="ask"))
    assert [asked["arguments"] for asked in person.asked] == [{"command": "rm x"}]


def test_a_turn_outside_the_worker_gives_the_agent_no_server(acp, monkeypatch):
    from openprogram.runtime.harnesses import host_tools
    monkeypatch.setattr(host_tools, "_tool", None)   # a Worker started by an earlier test leaves its own
    acp.script([_say("hi")])
    _turn(_request())
    assert acp.log("session/new")[0]["params"]["mcpServers"] == []


# -- the conversations an agent keeps itself ---------------------------------------------

def _chunk(kind, text, message=None):
    return {"sessionUpdate": kind, "content": {"type": "text", "text": text}, **({"messageId": message} if message else {})}


OLD_CHAT = [
    _chunk("user_message_chunk", "list the "), _chunk("user_message_chunk", "files, key sk-ant-api03-" + "a" * 40),
    _chunk("agent_thought_chunk", "looking"),
    {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "bash", "status": "pending", "rawInput": {"command": "ls"}},
    {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed", "content": _text("a.py")},
    _chunk("agent_message_chunk", "One "), _chunk("agent_message_chunk", "file."),
    {"sessionUpdate": "available_commands_update", "availableCommands": []},
]
KEEPS = {"loadSession": True, "sessionCapabilities": {"list": {}, "resume": {}}}


def _saved(updates, when="2026-12-01T10:00:00Z", title="Files"):
    return {"sessionId": "old-1", "cwd": "/no/such/folder", "title": title, "updatedAt": when, "updates": updates}


def test_an_agents_own_conversation_is_imported_and_grows_with_it(acp):
    from openprogram.interfaces.server.routes.execution.harnesses import agent_sessions, import_agent_sessions
    acp.script(capabilities=KEEPS, saved=[_saved(OLD_CHAT)])
    status, listed = agent_sessions("opencode")
    [row] = listed["candidates"]
    assert (status, row["state"], row["title"], row["source_id"]) == (200, "new", "Files", "old-1")
    [made] = import_agent_sessions("opencode", {"ids": ["old-1"]})[1]["results"]
    assert made["status"] == "created" and made["turns_added"] == 1
    said = acp.sessions.get_branch(made["session_id"])
    user, reply = [m for m in said if m.get("role") in ("user", "assistant")][-2:]
    assert user["content"].startswith("list the files") and "sk-ant-api03" not in json.dumps(said, default=str)
    assert "One file." in reply["content"] and "a.py" in json.dumps(said, default=str)

    # The session went on in the agent: only what is new comes over, although its time moved.
    more = [*OLD_CHAT, _chunk("user_message_chunk", "thanks"), _chunk("agent_message_chunk", "Sure.")]
    acp.script(capabilities=KEEPS, saved=[_saved(more, "2026-12-02T10:00:00Z")])
    assert agent_sessions("opencode")[1]["candidates"][0]["state"] == "updated"
    [grown] = import_agent_sessions("opencode", {})[1]["results"]
    assert (grown["status"], grown["session_id"], grown["turns_added"]) == ("appended", made["session_id"], 1)
    assert import_agent_sessions("opencode", {})[1]["results"] == []


def test_an_agent_that_gives_no_time_is_read_again_when_the_person_asks(acp, monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.conversations import sessions
    from openprogram.runtime.harnesses.acp import history
    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: None)
    acp.script(capabilities=KEEPS, saved=[_saved(OLD_CHAT[:2], None)])
    assert [row["status"] for row in history.import_sessions("opencode")] == ["empty"]
    assert history.list_sessions("opencode")[0]["state"] == "unchecked"
    # It was answered since, and later it went on.
    acp.script(capabilities=KEEPS, saved=[_saved(OLD_CHAT, None)])
    [made] = history.import_sessions("opencode")
    assert made["status"] == "created"
    [row] = history.list_sessions("opencode")
    assert (row["state"], row["session_id"]) == ("unchecked", made["session_id"])
    [same] = history.import_sessions("opencode", ["old-1"])
    assert (same["status"], same["session_id"]) == ("unchanged", made["session_id"])
    more = [*OLD_CHAT, _chunk("user_message_chunk", "thanks"), _chunk("agent_message_chunk", "Sure.")]
    acp.script(capabilities=KEEPS, saved=[_saved(more, None)])
    sessions._cmd_sessions_import([], "opencode", since_days=1)
    assert "1 appended" in capsys.readouterr().out
    [again] = history.import_sessions("opencode")
    assert (again["status"], again["session_id"]) == ("unchanged", made["session_id"])


def test_what_is_known_of_an_agent_is_read_once_for_a_list(acp, monkeypatch):
    from openprogram.runtime.harnesses.acp import history
    from openprogram.state.store.session.external_import.followed import Followed
    asked = []
    known = Followed.all
    monkeypatch.setattr(Followed, "all", lambda self, agent: asked.append(agent) or known(self, agent))
    acp.script(capabilities=KEEPS, saved=[{**_saved(OLD_CHAT), "sessionId": f"old-{n}"} for n in range(5)])
    assert len(history.list_sessions("opencode")) == 5
    assert asked == ["opencode"]


def test_a_session_that_ran_here_is_not_brought_in_again(acp):
    from openprogram.runtime.harnesses.acp import history
    acp.script([_say("hi")], capabilities=KEEPS)
    _run(_request())
    [thread] = [row["result"]["sessionId"] for row in acp.log.out() if "sessionId" in (row.get("result") or {})]
    acp.script(capabilities=KEEPS, saved=[{**_saved(OLD_CHAT), "sessionId": thread}])
    [row] = history.list_sessions("opencode")
    assert (row["state"], row["session_id"]) == ("imported", "s1")
    assert history.import_sessions("opencode") == []
    acp.script(capabilities=KEEPS, saved=[{**_saved(OLD_CHAT, None), "sessionId": thread}])
    assert history.list_sessions("opencode")[0]["state"] == "imported" and history.import_sessions("opencode") == []
    # A private conversation that ends removes it once, by the engine that made it.
    from openprogram.interfaces.server.server_runtime import private_chats
    assert [row[:2] for row in private_chats.engine_sessions("s1")] == [("opencode-harness", thread)]


def test_an_agent_that_does_not_list_its_conversations_says_so(acp):
    from openprogram.interfaces.server.routes.execution.harnesses import agent_sessions
    acp.script(capabilities={"loadSession": True})
    assert agent_sessions("opencode")[1]["code"] == "not_supported"
    assert agent_sessions("codex")[0] == 404


def test_the_command_line_imports_an_agents_conversations(acp, monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.conversations import sessions
    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: None)
    acp.script(capabilities=KEEPS, saved=[_saved(OLD_CHAT)])
    sessions._cmd_sessions_import(["old-1", "none"], "opencode", list_only=True)
    said = capsys.readouterr()
    assert "new] 2026-12-01  Files  old-1" in said.out and "none" in said.err
    sessions._cmd_sessions_import([], "opencode")
    assert "1 created" in capsys.readouterr().out
    sessions._cmd_sessions_import([], "opencode")
    assert "Nothing new" in capsys.readouterr().out


def test_the_command_line_imports_through_the_running_worker(acp, monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.conversations import sessions
    from openprogram.interfaces.server.routes.execution.harnesses import import_agent_sessions
    asked = []

    def http(_endpoint, method, path, body=None, **_):
        asked.append((method, path, body))
        return import_agent_sessions("opencode", body)

    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: object())
    monkeypatch.setattr(sessions, "_worker_http", http)
    acp.script(capabilities=KEEPS, saved=[_saved(OLD_CHAT)])
    sessions._cmd_sessions_import([], "opencode")
    assert asked == [("POST", "/api/harnesses/opencode/sessions/import", {"ids": ["old-1"]})]
    assert "1 created" in capsys.readouterr().out
