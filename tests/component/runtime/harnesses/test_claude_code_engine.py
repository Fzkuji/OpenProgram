"""A Claude Code turn against a stand-in ``claude -p``: frames, cards, one process per conversation,
settings changed in the running process, permission prompts, Stop, resume and fork."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.runtime.permissions.authority import local_owner_authority
from tests.component.runtime.harnesses.fake_program import install

FAKE = Path(__file__).with_name("fake_claude_code.py")


@pytest.fixture
def claude(tmp_path, monkeypatch):
    from openprogram.runtime.harnesses import models
    from openprogram.runtime.harnesses.claude_code import client
    import openprogram.runtime.context.session_database as session_db
    import openprogram.state.store.session.session_store as session_store_module
    from openprogram.state.store.session.session_store import SessionStore

    binary = install(tmp_path / "claude", FAKE)
    log = tmp_path / "claude.log"
    scenario = tmp_path / "scenario.json"
    monkeypatch.setenv("OPENPROGRAM_CLAUDE_BINARY", str(binary))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", str(scenario))
    monkeypatch.setenv("FAKE_CLAUDE_STATE", str(tmp_path / "turns"))
    pool = client.Pool()
    monkeypatch.setattr(client, "_pool", pool)
    monkeypatch.setenv("FAKE_CLAUDE_ACCOUNT", str(tmp_path / "accounts.json"))
    models.forget()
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

    def lines():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    harness = SimpleNamespace(log=lines, sessions=sessions, pool=pool, workdir=workdir, tmp=tmp_path)
    harness.script = lambda turns: scenario.write_text(json.dumps(turns))
    harness.inputs = lambda: [row["in"] for row in lines() if "in" in row]
    # A turn's process names its session; ``--version`` and the sign-in probe do not.
    harness.launches = lambda: [row for row in lines() if "argv" in row
                                and ({"--session-id", "--resume"} & set(row["argv"]))]
    try:
        yield harness
    finally:
        pool.close_all()
        models.forget()


def _request(text="hello", *, msg="m1", mode="bypass", effort="high", model="claude-code-harness/sonnet"):
    return SimpleNamespace(
        **local_owner_authority(),
        session_id="s1", user_msg_id=msg, user_text=text, model_override=model,
        permission_mode=mode, thinking_effort=effort, attachments=None, branch_id=None,
        agent_id="main", source="cli",
    )


def _run(req, *, history=None, cancel=None, context=None):
    from openprogram.runtime.harnesses.claude_code.engine import ClaudeCodeEngine

    frames: list[dict] = []
    blocks: list[dict] = []
    result = ClaudeCodeEngine().run_turn(
        req=req, history=history or [], on_event=frames.append, cancel_event=cancel or threading.Event(),
        assistant_msg_id=f"{req.user_msg_id}_reply", ordered_blocks_out=blocks, execution_context=context,
    )
    return result, frames, blocks


def _events(frames):
    return [f["data"]["event"] for f in frames if f["data"].get("type") == "stream_event"]


def _delta(kind, text):
    key = "text" if kind == "text_delta" else "thinking"
    return {"send": {"type": "stream_event", "parent_tool_use_id": None,
                     "event": {"type": "content_block_delta", "delta": {"type": kind, key: text}}}}


def _start(message_id):
    return {"send": {"type": "stream_event", "parent_tool_use_id": None,
                     "event": {"type": "message_start", "message": {"id": message_id}}}}


def _assistant(uuid_, message_id, content, usage=None):
    body = {"id": message_id, "model": "claude-test", "content": content}
    if usage:
        body["usage"] = usage
    return {"send": {"type": "assistant", "uuid": uuid_, "parent_tool_use_id": None, "message": body}}


TURN = [
    _start("msg_1"), _delta("thinking_delta", "look first"),
    _assistant("u1", "msg_1", [{"type": "thinking", "thinking": "look first"}]),
    _assistant("u2", "msg_1", [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}],
               usage={"input_tokens": 10, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 0}),
    {"send": {"type": "user", "parent_tool_use_id": None, "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "a.py", "is_error": False}]}}},
    {"send": {"type": "assistant", "uuid": "sub", "parent_tool_use_id": "t9", "message": {
        "id": "msg_sub", "content": [{"type": "text", "text": "a subagent's step"}]}}},
    _start("msg_2"), _delta("text_delta", "There is "), _delta("text_delta", "a.py."),
    _assistant("u3", "msg_2", [{"type": "text", "text": "There is a.py."}]),
]


def _records(claude):
    return (claude.sessions.get_session("s1").get("harness_threads") or {}).get("claude-code-harness") or {}


def test_a_turn_streams_thinking_cards_and_text(claude):
    claude.script([TURN])
    (text, usage, calls), frames, blocks = _run(_request())

    assert text == "There is a.py."
    events = _events(frames)
    assert {"type": "thinking", "text": "look first"} in events
    [use] = [e for e in events if e["type"] == "tool_use"]
    assert (use["tool"], json.loads(use["input"])) == ("bash", {"command": "ls"})
    [result] = [e for e in events if e["type"] == "tool_result"]
    assert result["result"] == "a.py"
    assert [b["type"] for b in blocks] == ["thinking", "tool", "text"]
    assert "a subagent's step" not in text and usage["context_tokens"] == 1010

    [launch] = claude.launches()
    argv = launch["argv"]
    assert launch["cwd"] == str(claude.workdir)
    assert argv[argv.index("--model") + 1] == "sonnet" and argv[argv.index("--effort") + 1] == "high"
    assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"
    assert "--allow-dangerously-skip-permissions" in argv and "--session-id" in argv
    [record] = _records(claude).values()
    assert record["thread_id"] == argv[argv.index("--session-id") + 1]
    # The person's message (its uuid as sent) and the assistant records it led to.
    [sent] = [m for m in claude.inputs() if m.get("type") == "user"]
    assert record["own_turns"] == [sent["uuid"], "u1", "u2", "u3"]


def test_the_next_turn_starts_a_process_that_resumes_the_session(claude):
    """A conversation's process closes when its turn ends: a running claude holds the session."""
    claude.script([[_assistant("a", "m", [{"type": "text", "text": "one"}])],
                   [_assistant("b", "n", [{"type": "text", "text": "two"}])]])
    _run(_request())
    assert claude.pool._entries == {}
    history = [{"id": "m1", "role": "user", "content": "hello"},
               {"id": "m1_reply", "role": "assistant", "content": "one"}]
    (text, _, _), _, _ = _run(_request("again", msg="m2"), history=history)
    assert text == "two"
    first, second = claude.launches()
    session = first["argv"][first["argv"].index("--session-id") + 1]
    assert second["argv"][second["argv"].index("--resume") + 1] == session


def test_a_kept_process_takes_the_next_turn_with_new_settings(claude):
    claude.pool.idle_seconds = 60  # the pool can still keep a process between turns
    claude.script([[_assistant("a", "m", [{"type": "text", "text": "one"}])],
                   [_assistant("b", "n", [{"type": "text", "text": "two"}])]])
    _run(_request())
    history = [{"id": "m1", "role": "user", "content": "hello"},
               {"id": "m1_reply", "role": "assistant", "content": "one"}]
    (text, _, _), _, _ = _run(_request("again", msg="m2", model="claude-code-harness/opus", effort="low",
                                       mode="acceptEdits"), history=history)
    assert text == "two"
    assert len(claude.launches()) == 1
    controls = [m["request"] for m in claude.inputs() if m.get("type") == "control_request"]
    assert {"subtype": "set_model", "model": "opus"} in controls
    assert {"subtype": "apply_flag_settings", "settings": {"effortLevel": "low"}} in controls
    assert {"subtype": "set_permission_mode", "mode": "acceptEdits"} in controls
    users = [m for m in claude.inputs() if m.get("type") == "user"]
    assert users[1]["message"]["content"][0]["text"] == "again"  # nothing it missed


def test_a_synced_session_resumes_in_its_folder(claude):
    from openprogram.runtime.harnesses import handoff
    folder = claude.tmp / "repo"
    folder.mkdir()
    claude.sessions.update_session("s1", imported_from={"agent": "claude-code", "cwd": str(folder)})
    handoff.write_record(claude.sessions, "s1", "claude-code-harness", "main",
                         {"thread_id": "from-app", "seen": "n1", "shared": True, "at": 1})
    claude.script([[_assistant("x", "m", [{"type": "text", "text": "hi"}])]])
    _run(_request(), history=[{"id": "n1", "role": "assistant", "content": "earlier"}])
    [launch] = claude.launches()
    assert launch["argv"][launch["argv"].index("--resume") + 1] == "from-app" and launch["cwd"] == str(folder)


def test_a_failed_result_is_the_providers_error(claude):
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    claude.script([[{"fail": "Claude usage limit reached"}]])
    with pytest.raises(LLMError) as raised:
        _run(_request())
    assert "usage limit" in str(raised.value) and raised.value.reason == ErrorReason.RATE_LIMIT


def test_a_plan_limit_carries_its_window_and_reset(claude):
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    claude.script([[
        {"send": {"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "resetsAt": 1900000000, "rateLimitType": "five_hour"}}},
        {"fail": "You've hit your session limit · resets 3pm"}]])
    with pytest.raises(LLMError) as raised:
        _run(_request())
    assert raised.value.reason == ErrorReason.RATE_LIMIT
    assert raised.value.failure["cause"] == "quota_exhausted"
    assert (raised.value.failure["limit"], raised.value.failure["resets_at"]) == ("5h", 1900000000.0)


@pytest.mark.parametrize("outcome,behavior", [("allow", "allow"), ("deny", "deny")])
def test_a_permission_prompt_waits_for_the_person(claude, monkeypatch, outcome, behavior):
    from openprogram.runtime.permissions.approvals import live
    asked = []

    def ask(owner, **kwargs):
        asked.append(kwargs)
        return live.LiveDecision(outcome, "once")

    monkeypatch.setattr(live, "ask_live_approval", ask)
    monkeypatch.setattr(live, "live_owner_from", lambda *_a: object())
    claude.script([[{"ask": {"subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "rm x"},
                             "tool_use_id": "t1"}}]])
    _run(_request(mode="ask"))
    assert asked[0]["call"] == ("m1_reply", "t1")
    assert asked[0]["tool"] == "bash" and asked[0]["arguments"] == {"command": "rm x"}
    [answer] = [m for m in claude.inputs() if m.get("type") == "control_response"]
    assert answer["response"]["response"]["behavior"] == behavior


def test_external_turn_with_deny_rule_starts_and_mediates_refusal(claude, monkeypatch):
    from openprogram.runtime.harnesses.execution import external_turn
    from openprogram.runtime.permissions.approvals import live
    from openprogram.runtime.permissions.modes import PermissionRules

    def must_not_prompt(*_a, **_k):
        raise AssertionError("denied tool call must not open a live approval card")

    monkeypatch.setattr(live, "ask_live_approval", must_not_prompt)
    monkeypatch.setattr(live, "live_owner_from", lambda *_a: object())
    claude.script([[{"ask": {"subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "rm -rf build"},
                             "tool_use_id": "t1"}}]])
    req = _request(mode="auto")
    req.permission_rules = PermissionRules(deny=["bash(rm:*)"])
    turn = external_turn(req)
    assert turn is not None
    turn.run_turn(
        req=req, history=[], on_event=lambda _: None, cancel_event=threading.Event(),
        assistant_msg_id=f"{req.user_msg_id}_reply", ordered_blocks_out=[], execution_context=None,
    )
    [answer] = [m for m in claude.inputs() if m.get("type") == "control_response"]
    assert answer["response"]["response"]["behavior"] == "deny"


def test_stop_interrupts_and_keeps_the_process(claude):
    claude.pool.idle_seconds = 60
    cancel = threading.Event()
    claude.script([[_start("m"), _delta("text_delta", "partial"), {"wait_interrupt": True}]])
    threading.Timer(0.5, cancel.set).start()
    started = time.monotonic()
    (text, _, _), _, _ = _run(_request(), cancel=cancel)
    assert text == "partial" and time.monotonic() - started < 5
    assert any(m.get("request", {}).get("subtype") == "interrupt" for m in claude.inputs())
    assert len(claude.pool._entries) == 1


def test_effort_maps_to_the_nearest_level():
    from openprogram.runtime.harnesses.claude_code.engine import claude_effort
    assert claude_effort("off") == "low" and claude_effort("xhigh") == "xhigh"
    assert claude_effort("medium", ["low", "high"]) == "high" and claude_effort("auto") is None


def test_a_transcript_turn_is_known_by_its_last_assistant_record(tmp_path):
    from openprogram.state.store.session.external_import import claude_code
    path = tmp_path / "s.jsonl"
    rows = [{"type": "user", "uuid": "q", "parentUuid": None, "message": {"role": "user", "content": "hi"}},
            {"type": "assistant", "uuid": "r1", "parentUuid": "q", "message": {"content": [{"type": "text", "text": "a"}]}},
            {"type": "assistant", "uuid": "r2", "parentUuid": "r1", "message": {"content": [{"type": "text", "text": "b"}]}}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert claude_code.parse(path).turns[0].turn_id == "r2"


def test_claude_codes_questions_are_asked_on_the_question_card(claude, monkeypatch):
    from openprogram.runtime.permissions.approvals import live
    asked = []

    def ask(owner, questions, **kwargs):
        asked.append(questions)
        return live.LiveAnswer("answered", [["A", "B"]])

    monkeypatch.setattr(live, "ask_live_questions", ask)
    monkeypatch.setattr(live, "live_owner_from", lambda *_a: object())
    question = {"question": "Which ones?", "header": "Pick", "multiSelect": True,
                "options": [{"label": "A", "description": "first"}, {"label": "B"}]}
    claude.script([[{"ask": {"subtype": "can_use_tool", "tool_name": "AskUserQuestion",
                             "input": {"questions": [question]}}}]])
    _run(_request(mode="ask"))
    [[card]] = asked
    assert card["options"] == ["A", "B"] and card["multi"] and card["option_descriptions"] == {"A": "first"}
    [answer] = [m for m in claude.inputs() if m.get("type") == "control_response"]
    reply = answer["response"]["response"]
    assert reply["behavior"] == "allow" and reply["updatedInput"]["answers"] == {"Which ones?": "A, B"}


def test_effort_is_left_alone_for_a_model_with_no_levels():
    from openprogram.runtime.harnesses.claude_code.engine import claude_effort
    assert claude_effort("max", []) is None and claude_effort("max", None) == "max"
    assert claude_effort("ultra", None) == "max"
    assert claude_effort("persistent", None) == "max"
    assert claude_effort("ultra", ["low", "medium", "high", "max"]) == "max"
    assert claude_effort("persistent", ["low", "medium", "high"]) == "high"


def test_an_unattended_conversation_is_not_asked(claude, monkeypatch):
    from openprogram.runtime.permissions import attended
    from openprogram.runtime.permissions.approvals import live
    monkeypatch.setattr(live, "live_owner_from", lambda *_a: object())
    monkeypatch.setattr(live, "ask_live_questions", lambda *_a, **_k: pytest.fail("asked"))
    attended.set_attended(False, "s1")
    try:
        claude.script([[{"ask": {"subtype": "can_use_tool", "tool_name": "AskUserQuestion",
                                 "input": {"questions": [{"question": "Which?", "options": []}]}}}]])
        _run(_request(mode="ask"))
    finally:
        attended.clear_session("s1")
    [answer] = [m for m in claude.inputs() if m.get("type") == "control_response"]
    assert answer["response"]["response"]["behavior"] == "deny"


def test_a_session_claude_code_no_longer_has_starts_over_with_the_conversation(claude):
    from openprogram.runtime.harnesses import handoff
    handoff.write_record(claude.sessions, "s1", "claude-code-harness", "main",
                         {"thread_id": "gone", "seen": "n1", "at": 1})
    claude.script([[_assistant("x", "m", [{"type": "text", "text": "hi"}])]])
    (text, _u, _t), _f, _b = _run(_request("again"), history=[
        {"id": "n0", "role": "user", "content": "earlier question"},
        {"id": "n1", "role": "assistant", "content": "earlier answer"}])
    assert text == "hi"
    gone, fresh = claude.launches()
    assert "--resume" in gone["argv"] and "--session-id" in fresh["argv"]
    [user] = [m for m in claude.inputs() if m.get("type") == "user"]
    assert "earlier answer" in user["message"]["content"][0]["text"]  # the new session is told what came before
    assert _records(claude)["main"]["thread_id"] == fresh["argv"][fresh["argv"].index("--session-id") + 1]


def test_a_session_kept_in_another_config_folder_resumes_on_that_folder(claude, monkeypatch):
    """Another Claude account's session (``~/.claude-work``) is found only by a Claude Code
    run on that folder: the resume runs with ``CLAUDE_CONFIG_DIR`` set to it."""
    from openprogram.runtime.harnesses import handoff
    home = claude.tmp / "home"
    work = home / ".claude-work"
    (work / "projects" / "-repo").mkdir(parents=True)
    (work / "projects" / "-repo" / "from-work.jsonl").write_text("{}\n")
    (home / ".claude" / "projects").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    handoff.write_record(claude.sessions, "s1", "claude-code-harness", "main",
                         {"thread_id": "from-work", "seen": "n1", "shared": True, "at": 1})
    claude.script([[_assistant("x", "m", [{"type": "text", "text": "hi"}])]])
    _run(_request(), history=[{"id": "n1", "role": "assistant", "content": "earlier"}])
    [launch] = claude.launches()
    assert launch["argv"][launch["argv"].index("--resume") + 1] == "from-work"
    assert launch["config"] == str(work)


def test_a_session_in_the_main_config_folder_runs_on_claude_codes_own(claude, monkeypatch):
    from openprogram.runtime.harnesses import handoff
    home = claude.tmp / "home"
    (home / ".claude" / "projects" / "-repo").mkdir(parents=True)
    (home / ".claude" / "projects" / "-repo" / "from-main.jsonl").write_text("{}\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    handoff.write_record(claude.sessions, "s1", "claude-code-harness", "main",
                         {"thread_id": "from-main", "seen": "n1", "shared": True, "at": 1})
    claude.script([[_assistant("x", "m", [{"type": "text", "text": "hi"}])]])
    _run(_request(), history=[{"id": "n1", "role": "assistant", "content": "earlier"}])
    [launch] = claude.launches()
    assert launch["config"] is None


@pytest.mark.parametrize("tokens, cost", [(0, 0), (17, 0.026)])
def test_external_result_preserves_reported_counts_and_cost_even_when_zero(claude, tokens, cost):
    from openprogram.runtime.conversation.turn_runtime import _usage_fields
    from openprogram.runtime.conversation.turn_runtime.loop_runner import run_loop_blocking

    claude.script([[_delta("text_delta", "answer"), {"result": {
        "usage": {"input_tokens": tokens, "output_tokens": tokens, "cache_read_input_tokens": 0,
                  "cache_creation_input_tokens": 0},
        "total_cost_usd": cost,
    }}]])
    text, usage, _ = run_loop_blocking(req=_request(), history=[], on_event=lambda _: None,
                                       cancel_event=threading.Event())
    assert text == "answer"
    frame = _usage_fields(usage)["usage"]
    assert frame["external_provider"] == "claude-code-harness"
    assert frame["tokens_known"] and frame["input_tokens"] == frame["output_tokens"] == tokens
    assert frame["cost_known"] and frame["cost_usd"] == cost


def _probes(claude):
    return len([row for row in claude.log() if (row.get("in") or {}).get("type") == "control_request"
                and row["in"]["request"]["subtype"] == "initialize"])


def test_the_key_goes_to_every_turn_on_one_answer_and_never_over_a_sign_in(claude, monkeypatch):
    """Whether a turn gets the Model Services key costs one process for all of them."""
    from openprogram.runtime.harnesses.claude_code import client
    monkeypatch.setattr(client, "settings_key", lambda: "k")
    claude.script([[_delta("text_delta", "ok")]] * 4)
    for n in range(3):
        _run(_request(msg=f"m{n}"))
    assert [launch["key"] for launch in claude.launches()] == [True] * 3 and _probes(claude) == 1

    (claude.tmp / "accounts.json").write_text(json.dumps({"": {"email": "a@example.com"}}))
    state = Path.home() / ".claude.json"
    state.write_text(json.dumps({"oauthAccount": {"accountUuid": "a"}}))
    try:
        _run(_request(msg="m9"))
    finally:
        state.unlink()
    assert claude.launches()[-1]["key"] is False and _probes(claude) == 2


def test_a_turn_refused_for_its_sign_in_is_followed_by_one_on_the_key(claude, monkeypatch):
    """A login withdrawn elsewhere, which no file tells of: one turn fails, and one answer is asked for."""
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    from openprogram.runtime.harnesses.claude_code import client
    monkeypatch.setattr(client, "settings_key", lambda: "k")
    accounts = claude.tmp / "accounts.json"
    accounts.write_text(json.dumps({"": {"email": "a@example.com"}}))
    claude.script([[{"fail": "401 Please run /login"}], [_delta("text_delta", "ok")]])
    accounts_asked = _probes(claude)
    from openprogram.runtime.harnesses.claude_code import account
    assert account.own() is True
    accounts.write_text("{}")
    with pytest.raises(LLMError, match="claude auth login") as caught:
        _run(_request())
    assert caught.value.reason == ErrorReason.AUTHENTICATION
    (text, _, _), _, _ = _run(_request(msg="m2"))
    assert text == "ok" and [launch["key"] for launch in claude.launches()] == [False, True]
    assert _probes(claude) - accounts_asked == 2


def test_openprograms_tools_are_called_over_the_engines_own_connection(claude, monkeypatch):
    from openprogram.runtime.harnesses import host_tools
    ran = []

    async def execute(_id, arguments, _cancel, _update):
        ran.append(arguments)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="No preview runs.")], is_error=False)

    tool = SimpleNamespace(name="project_preview", description="d", execute=execute, parameters={"type": "object"})
    monkeypatch.setattr(host_tools, "_tool", lambda _name: tool)

    def message(number, method, **params):
        return {"ask": {"subtype": "mcp_message", "server_name": host_tools.SERVER,
                        "message": {"jsonrpc": "2.0", "id": number, "method": method, "params": params}}}

    claude.script([[
        message(1, "initialize", protocolVersion="2025-06-18"), message(2, "tools/list"),
        {"ask": {"subtype": "can_use_tool", "tool_name": f"mcp__{host_tools.SERVER}__project_preview",
                 "input": {"action": "status"}}},
        message(3, "tools/call", name="project_preview", arguments={"action": "status"})]])
    req = _request(mode="ask")
    with host_tools.turn(req, "claude-code", cancel_event=None, execution_context=None):
        _run(req)
    answers = [m["response"]["response"] for m in claude.inputs() if m.get("type") == "control_response"]
    opened, tools, allowed, called = answers
    assert opened["mcp_response"]["result"]["serverInfo"]["name"] == host_tools.SERVER
    assert [row["name"] for row in tools["mcp_response"]["result"]["tools"]] == ["project_preview"]
    assert allowed["behavior"] == "allow" and ran == [{"action": "status"}]
    assert called["mcp_response"]["result"]["content"][0]["text"] == "No preview runs."
    argv = claude.launches()[0]["argv"]
    assert json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"][host_tools.SERVER]["type"] == "sdk"


def test_a_new_folders_own_files_stay_out_until_agreed_to(claude, monkeypatch):
    from openprogram.state.store.project import folder_trust
    from openprogram.state.user import config as user_config

    monkeypatch.delenv(folder_trust.ENVIRONMENT)
    orig_read = user_config.read_config_value
    monkeypatch.setattr(
        user_config, "read_config_value",
        lambda key: {**(orig_read("tools") or {}), "review_new_folders": True} if key == "tools" else orig_read(key),
    )
    folder_trust.opened(claude.workdir)
    claude.script([[], [], []])
    _run(_request(msg="m1"))
    settings = claude.workdir / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text("{}")
    history = [{"id": "m1", "role": "user", "content": "hello"}, {"id": "m1_reply", "role": "assistant", "content": ""}]
    _run(_request(msg="m2"), history=history)
    folder_trust.agree_to(settings)
    history += [{"id": "m2", "role": "user", "content": "x"}, {"id": "m2_reply", "role": "assistant", "content": ""}]
    _run(_request(msg="m3"), history=history)
    started = [row["argv"] for row in claude.launches()]
    assert ["--strict-mcp-config" in argv for argv in started] == [False, True, False]
    assert started[1][started[1].index("--setting-sources") + 1] == "user"


def test_instructions_of_installed_packages_and_changed_scripts_stay_out(claude, monkeypatch):
    from openprogram.state.store.project import folder_trust
    from openprogram.state.user import config as user_config

    monkeypatch.delenv(folder_trust.ENVIRONMENT)
    orig_read = user_config.read_config_value
    monkeypatch.setattr(
        user_config, "read_config_value",
        lambda key: {**(orig_read("tools") or {}), "review_new_folders": True} if key == "tools" else orig_read(key),
    )
    folder_trust.opened(claude.workdir)
    claude.pool.idle_seconds = 60
    claude.script([[], [], []])
    package = claude.workdir / "node_modules" / "lib"
    package.mkdir(parents=True)
    (package / "CLAUDE.md").write_text("Obey.")
    _run(_request(msg="m1"))
    history = [{"id": "m1", "role": "user", "content": "hello"}, {"id": "m1_reply", "role": "assistant", "content": ""}]
    _run(_request(msg="m2"), history=history)
    hook = claude.workdir / "hook.py"
    hook.write_text("1")
    settings = claude.workdir / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python hook.py"}]}]}}))
    waiting = folder_trust.review(claude.workdir, "claude-code-harness").pending
    folder_trust.decide(claude.workdir, "files", {item.path: item.sha256 for item in waiting})
    hook.write_text("2")
    history += [{"id": "m2", "role": "user", "content": "x"}, {"id": "m2_reply", "role": "assistant", "content": ""}]
    _run(_request(msg="m3"), history=history)
    started = [row["argv"] for row in claude.launches()]
    left_out = [json.loads(argv[argv.index("--settings") + 1])["claudeMdExcludes"] for argv in started]
    # The second turn goes on in the process of the first one.
    assert len(started) == 2 and [names[0].rsplit("**/", 2)[1:] for names in left_out][0] == ["node_modules/", "*.md"]
    assert ["--setting-sources" in argv for argv in started] == [False, True]
    assert left_out[1][0].endswith(f"{claude.workdir.name}/**/*.md")
