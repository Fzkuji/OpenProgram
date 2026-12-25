"""Claude Code beside its Claude plan sign-in, after yetone/magpie's
``claude_login_test.go``, ``gateway/claude_signin_test.go`` and
``gateway/claude_subscription_test.go`` (MIT).

The user's ``claude`` is faked by a script that speaks Claude Code's
stream-JSON and drives the run's own MCP helper, as Claude Code does: the
tests check what the run is started with and told, that Anthropic's own
models are answered by it, and that the sign-in Claude Code sends reaches
nothing at all."""
from __future__ import annotations

import asyncio
import http.server
import json
import shlex
import stat
import sys
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from openprogram.models.gateway.claude_plan import plan as claude_plan
from openprogram.models.gateway.agents import claude_code as cc

from .test_agent_claude_code_env import home, _json, _off, _on  # noqa: F401 - fixtures
from .test_gateway_protocols import REF, _sse, provider  # noqa: F401 - fixtures

SIGN_IN = "sk-ant-oat01-" + "s" * 24  # made up, of a sign-in's shape

FAKE_CLAUDE = r'''
import json, os, subprocess, sys, uuid

log = open(os.environ["FAKE_CLAUDE_LOG"], "a", encoding="utf-8")
def note(value):
    log.write(json.dumps(value) + "\n"); log.flush()
def out(value):
    sys.stdout.write(json.dumps(value) + "\n"); sys.stdout.flush()
def event(value):
    out({"type": "stream_event", "event": value})

args = sys.argv[1:]
note({"argv": args, "env": dict(os.environ), "pid": os.getpid()})
# the session, kept as Claude Code keeps it: <config>/projects/<folder>/<sid>.jsonl
config = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.environ["HOME"], ".claude")
sid = args[args.index("--resume") + 1] if "--resume" in args else args[args.index("--session-id") + 1]
folder = os.path.join(config, "projects", "-work")
os.makedirs(folder, exist_ok=True)
session = os.path.join(folder, sid + ".jsonl")
had = open(session, encoding="utf-8").read().splitlines() if "--resume" in args else []
note({"resumed": sid, "lines": had} if "--resume" in args else {"new": sid})
def row(value):
    with open(session, "a", encoding="utf-8") as f:
        f.write(json.dumps({**value, "sessionId": sid, "uuid": str(uuid.uuid4())}, separators=(",", ":")) + "\n")
server = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["openprogram"]
helper, ids = None, iter(range(1, 1000))
def rpc(method, params):
    number = next(ids)
    helper.stdin.write(json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}) + "\n")
    helper.stdin.flush()
    while True:
        answer = json.loads(helper.stdout.readline())
        if answer.get("id") == number:
            return answer

def reply(text, number):
    event({"type": "message_start", "message": {"id": f"msg_{number}", "usage": {"input_tokens": 7}}})
    event({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
    event({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}})
    event({"type": "content_block_stop", "index": 0})
    event({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}})
    event({"type": "message_stop"})
    out({"type": "assistant", "message": {"id": f"msg_{number}", "content": [{"type": "text", "text": text}]}})
    row({"type": "assistant", "message": {"id": f"msg_{number}", "role": "assistant",
                                          "content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}})
    out({"type": "result", "subtype": "success", "is_error": False, "result": text})

turns = sum(1 for line in had if json.loads(line)["type"] == "assistant")
slow = slowed = False
for line in sys.stdin:
    told = json.loads(line)
    note({"stdin": told})
    if told.get("type") == "control_request":
        request = told["request"]
        answer = {"rewound": True} if request["subtype"] == "rewind_conversation" else {}
        out({"type": "control_response", "response": {"subtype": "success", "request_id": told["request_id"],
                                                      "response": answer}})
        if request["subtype"] == "rewind_conversation" and slow:
            slow = False
            out({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "interrupted"})
        continue
    if turns == 0 and not had:
        out({"type": "system", "subtype": "init", "session_id": sid})
    turns += 1
    row({"type": "user", "message": {"role": "user", "content": told["message"]["content"]}})
    words = "".join(b.get("text", "") for b in told["message"]["content"] if b.get("type") == "text")
    if "go slow" in words and not slowed:
        # a reply under way, till the caller goes away
        slow = slowed = True
        event({"type": "message_start", "message": {"id": "msg_slow", "usage": {"input_tokens": 7}}})
        event({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
        event({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "partial"}})
        continue
    if "fail" in words:
        out({"type": "result", "subtype": "success", "is_error": True,
             "result": "Invalid API key · Please run /login"})
    elif "use the tool" in words:
        helper = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True)
        rpc("initialize", {})
        tool = rpc("tools/list", {})["result"]["tools"][0]["name"]
        event({"type": "message_start", "message": {"id": "msg_call", "usage": {"input_tokens": 5}}})
        event({"type": "content_block_start", "index": 0, "content_block": {
            "type": "tool_use", "id": "toolu_1", "name": "mcp__openprogram__" + tool, "input": {}}})
        event({"type": "content_block_delta", "index": 0,
               "delta": {"type": "input_json_delta", "partial_json": "{\"path\": \"a.txt\"}"}})
        event({"type": "content_block_stop", "index": 0})
        event({"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 2}})
        event({"type": "message_stop"})
        answer = rpc("tools/call", {"name": tool, "arguments": {"path": "a.txt"},
                                    "_meta": {"claudecode/toolUseId": "toolu_1"}})
        note({"tool_answer": answer})
        reply("got " + answer["result"]["content"][0]["text"], turns)
    else:
        reply(f"plan turn {turns}", turns)
'''


def _installed(script: Path, fake: Path) -> Path:
    """``fake`` run by ``script``: a shell script, on Windows a batch file as an installer writes one."""
    if sys.platform == "win32":
        script = script.with_suffix(".cmd")
        script.write_text(f'@"{sys.executable}" "{fake}" %*\n', encoding="utf-8")
        return script
    script.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fake))} \"$@\"\n",
                      encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


@pytest.fixture
def fake_claude(tmp_path, monkeypatch, home):  # noqa: F811 - fixtures
    """The user's ``claude``, faked; its log of how it was run and told."""
    script = tmp_path / "bin" / "claude"
    script.parent.mkdir()
    fake = tmp_path / "bin" / "claude_fake.py"
    fake.write_text(FAKE_CLAUDE, encoding="utf-8")
    script = _installed(script, fake)
    log = tmp_path / "claude.log"
    monkeypatch.setattr(claude_plan, "binary", lambda: str(script))
    # the fake is a claude -p: the interactive mode's helper is tested by its parts
    monkeypatch.setattr(claude_plan, "TUI_RUNS", False)
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    # what the gateway's own environment may carry: none of it reaches the run
    for name, value in {"ANTHROPIC_BASE_URL": "http://127.0.0.1:18100/gateway/anthropic",
                        "ANTHROPIC_AUTH_TOKEN": "opgw-gateway-key", "CLAUDE_CODE_OAUTH_TOKEN": SIGN_IN,
                        "ANTHROPIC_DEFAULT_OPUS_MODEL": "deepseek/deepseek-chat", "DO_NOT_TRACK": "1"}.items():
        monkeypatch.setenv(name, value)

    # the run's tool calls come back here (the Worker's /gateway/claude-plan/mcp in the App)
    class Back(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - the handler's name
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            status, answer = asyncio.run(claude_plan.mcp_call(self.path.rsplit("/", 1)[-1], body))
            raw = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    back = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Back)
    threading.Thread(target=back.serve_forever, daemon=True).start()
    monkeypatch.setattr(claude_plan, "_callback_url",
                        lambda token: f"http://127.0.0.1:{back.server_address[1]}/cb/{token}")
    try:
        yield log
    finally:
        claude_plan.end_all()
        back.shutdown()


def _log(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


@pytest.fixture
def plan_client(home, provider):  # noqa: F811 - fixtures
    from openprogram.interfaces.server.routes import gateway
    from openprogram.models.gateway.attribution import take_agent_path
    inner = FastAPI()
    gateway.register(inner)

    async def app(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            take_agent_path(scope)
        await inner(scope, receive, send)
    with TestClient(app) as client:
        yield client


def _base(agent: str = "claude_code") -> str:
    from openprogram.models.gateway.keys import path_key, token_for
    return f"/gateway/agent/{path_key(token_for(agent))}/anthropic"


def _turn(model: str, *messages, **more) -> dict:
    return {"model": model, "max_tokens": 10, "stream": True,
            "messages": list(messages) or [{"role": "user", "content": "hi"}], **more}


def _signed() -> dict:
    return {"Authorization": f"Bearer {SIGN_IN}", "anthropic-beta": "oauth-2025-04-20,claude-code-20250219",
            "anthropic-version": "2023-06-01", "x-app": "cli"}


def _text(reply) -> str:
    return "".join(e.get("delta", {}).get("text", "") for _, e in _sse(reply.text))


# The Sign-in field (claude_login_test.go)

def test_sign_in_field_offers_the_claude_plan_with_its_note() -> None:
    field = next(f for f in cc.agent().fields if f.key == "login")
    assert field.quiet and [o[0] for o in field.options()] == ["claudeai"]
    note = field.options()[0][2]
    assert "your own Claude Code" in note and "never leaves it" in note and "OpenProgram's providers" in note


def test_kept_sign_in_writes_no_key_and_leaves_the_tiers_to_claude_code(home) -> None:  # noqa: F811
    from openprogram.models.gateway.keys import path_key, token_for
    settings = home / ".claude" / "settings.json"
    settings.write_text(json.dumps({"theme": "dark"}))
    _on(login="claudeai", opus="openrouter/gpt-6")
    data = _json(settings)
    env = data["env"]
    # no key: Claude Code stays signed in to its plan and sends that sign-in
    assert env["ANTHROPIC_AUTH_TOKEN"] == ""
    assert env["ANTHROPIC_BASE_URL"] == (f"http://127.0.0.1:18100/gateway/agent/{path_key(token_for('claude_code'))}"
                                         "/anthropic")
    # a tier picked is OpenProgram's; one not picked is Claude Code's own Claude model
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "openrouter/gpt-6"
    for name in ("ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                 "ANTHROPIC_DEFAULT_FABLE_MODEL", "ANTHROPIC_SMALL_FAST_MODEL"):
        assert name not in env
    assert data["model"] == "deepseek/deepseek-chat"
    # back to OpenProgram's key: the key and the following tiers come back
    _on(login="", opus="openrouter/gpt-6")
    env = _json(settings)["env"]
    assert env["ANTHROPIC_AUTH_TOKEN"] == token_for("claude_code")
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:18100/gateway/anthropic"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "deepseek/deepseek-chat"
    assert env["ANTHROPIC_SMALL_FAST_MODEL"] == env["ANTHROPIC_DEFAULT_HAIKU_MODEL"]
    _off()
    assert _json(settings) == {"theme": "dark"}


# The gateway: Anthropic's own models answered by the user's own claude (claude_subscription_test.go)

def test_claude_model_is_answered_by_the_users_own_claude(plan_client, fake_claude, provider) -> None:  # noqa: F811
    reply = plan_client.post(_base() + "/v1/messages?beta=true", headers=_signed(), json=_turn(
        "claude-opus-5-5[1m]", system="You are helpful.\nPrimary working directory: /nowhere/at/all"))
    assert reply.status_code == 200, reply.text
    assert _text(reply) == "plan turn 1"
    assert not provider.calls
    lines = _log(fake_claude)
    started, told = next(x for x in lines if "argv" in x), next(x for x in lines if "stdin" in x)
    argv, env = started["argv"], started["env"]
    # Claude Code's own model, none of its tools, the user's settings unread
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5"
    assert argv[argv.index("--tools") + 1] == "" and argv[argv.index("--setting-sources") + 1] == ""
    assert {"-p", "--strict-mcp-config", "--session-id", "--dangerously-skip-permissions"} <= set(argv)
    assert "--no-session-persistence" not in argv
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "" and settings["disableDeepLinkRegistration"] == "disable"
    # no gateway, no key: it asks Anthropic on the sign-in it keeps itself
    for name in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY",
                 "ANTHROPIC_DEFAULT_OPUS_MODEL"):
        assert name not in env
    assert env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "0" and env["DISABLE_AUTO_COMPACT"] == "1"
    assert env["CLAUDE_CODE_PROMPT_CACHE_TTL"] == "1h" and env["DO_NOT_TRACK"] == "1"
    # the caller's instructions in a block of their own, its work place said to be elsewhere
    words = told["stdin"]["message"]["content"][0]["text"]
    assert words.startswith("<external_system_instructions>\nYou are helpful.")
    assert "nothing has changed" in words and "Human: hi" in json.dumps(told)
    # the sign-in Claude Code sent reached nothing
    assert SIGN_IN not in fake_claude.read_text(encoding="utf-8")


def test_tools_go_round_the_caller_and_the_run_waits_for_the_next_turn(plan_client, fake_claude, provider) -> None:  # noqa: F811
    tools = [{"name": "read_file", "description": "Read a file",
              "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}}]
    first = {"role": "user", "content": "please use the tool"}
    reply = plan_client.post(_base() + "/v1/messages", headers=_signed(),
                             json=_turn("claude-sonnet-5-5", first, tools=tools))
    assert reply.status_code == 200, reply.text
    events = _sse(reply.text)
    call = next(e["content_block"] for name, e in events if name == "content_block_start"
                and e["content_block"]["type"] == "tool_use")
    assert call["name"] == "read_file"
    assert any(e.get("delta", {}).get("stop_reason") == "tool_use" for _, e in events)
    asked = {"role": "assistant", "content": [{"type": "tool_use", "id": call["id"], "name": "read_file",
                                               "input": {"path": "a.txt"}}]}
    result = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "file body"}]}
    reply = plan_client.post(_base() + "/v1/messages", headers=_signed(),
                             json=_turn("claude-sonnet-5-5", first, asked, result, tools=tools))
    assert reply.status_code == 200, reply.text
    assert _text(reply) == "got file body"
    # the conversation's next turn: the same Claude Code, told only what is new
    answered = {"role": "assistant", "content": [{"type": "text", "text": "got file body"}]}
    reply = plan_client.post(_base() + "/v1/messages", headers=_signed(), json=_turn(
        "claude-sonnet-5-5", first, asked, result, answered, {"role": "user", "content": "and again"}, tools=tools))
    assert _text(reply) == "plan turn 2"
    lines = _log(fake_claude)
    assert len({line["pid"] for line in lines if "pid" in line}) == 1
    second = [line["stdin"] for line in lines if "stdin" in line][1]
    assert second["message"]["content"] == [{"type": "text", "text": "and again"}]
    assert not provider.calls and SIGN_IN not in fake_claude.read_text(encoding="utf-8")


def test_a_failed_plan_turn_is_never_a_401(plan_client, fake_claude) -> None:
    reply = plan_client.post(_base() + "/v1/messages", headers=_signed(),
                             json=_turn("claude-haiku-5-5", {"role": "user", "content": "fail now"}))
    assert reply.status_code != 401 and "isn't signed in to a Claude plan" in reply.text
    assert SIGN_IN not in reply.text


def test_openprogram_model_is_served_here_and_runs_no_claude(plan_client, fake_claude, provider) -> None:  # noqa: F811
    provider.replies.append([("text", "from OpenProgram")])
    reply = plan_client.post(_base() + "/v1/messages", json=_turn(REF), headers=_signed())
    assert reply.status_code == 200 and provider.calls
    assert _text(reply) == "from OpenProgram"
    assert not _log(fake_claude)


def test_only_claude_codes_own_address_and_sign_in_run_claude(plan_client, fake_claude) -> None:
    # no path key, another agent's path key, a key not a sign-in, a model no Claude model: as today
    assert plan_client.post("/gateway/anthropic/v1/messages", json=_turn("claude-opus-5-5"),
                            headers=_signed()).status_code == 404
    assert plan_client.post(_base("claude-science") + "/v1/messages", json=_turn("claude-opus-5-5"),
                            headers=_signed()).status_code == 404
    assert plan_client.post(_base() + "/v1/messages", json=_turn("claude-opus-5-5"),
                            headers={"Authorization": "Bearer opgw-something"}).status_code == 404
    assert plan_client.post(_base() + "/v1/messages", json=_turn("nobody/none"), headers=_signed()).status_code == 404
    assert not _log(fake_claude)
    # a run's tool calls come back only by Claude Code's own address, with a run's token
    assert plan_client.post("/gateway/claude-plan/mcp/nothing", json={"tool_call_id": "x"}).status_code == 404
    assert plan_client.post(_base().removesuffix("/anthropic") + "/claude-plan/mcp/nothing",
                            json={"tool_call_id": "x"}).status_code == 404


# What a run is told and run with (claude_subscription.go)

def test_run_name_marks_unknown_long_models_only() -> None:
    assert claude_plan.run_name("claude-opus-5-5") == "claude-opus-5-5"
    assert claude_plan.run_name("claude-opus-5-9") == "claude-opus-5-9[1m]"
    assert claude_plan.run_name("claude-sonnet-4-6") == "claude-sonnet-4-6"


def test_tool_names_claude_code_can_call() -> None:
    assert claude_plan.bridge_name("read_file") == "mcp__openprogram__read_file"
    odd = claude_plan.tool_name("files.read/all")
    assert odd.startswith("files_read_all_") and len(odd) == len("files_read_all_") + 12


def test_whole_conversation_marks_the_turns_answered() -> None:
    msgs = [claude_plan.Msg("user", [{"kind": "text", "text": "one"}]),
            claude_plan.Msg("assistant", [{"kind": "text", "text": "two"}]),
            claude_plan.Msg("user", [{"kind": "text", "text": "three"}])]
    blocks = claude_plan.render_prompt("x-anthropic-billing-header: cc_version=1;\nBe brief.", msgs, [])
    # the caller's instructions a block of their own, the one marked for the cache
    assert blocks[0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    words = "".join(block["text"] for block in blocks)
    assert "billing" not in words and "<external_system_instructions>\nBe brief." in words
    assert words.index("<conversation_history>") < words.index("Human: one") < words.index("<current_turn>")
    assert words.index("<current_turn>") < words.index("Human: three") and words.endswith("</current_turn>")
    assert claude_plan.render_turn(msgs[2:], []) == [{"type": "text", "text": "three"}]


def test_run_env_keeps_nothing_of_the_gateway(tmp_path) -> None:
    env = claude_plan.run_env({"PATH": "/bin", "ANTHROPIC_BASE_URL": "x", "ANTHROPIC_API_KEY": "k",
                               "CLAUDE_CODE_OAUTH_TOKEN": SIGN_IN, "ANTHROPIC_SMALL_FAST_MODEL": "m",
                               "CLAUDECODE": "1"}, "5m", tmp_path)
    assert env["PATH"] == "/bin" and env["CLAUDE_CONFIG_DIR"] == str(tmp_path)
    assert env["CLAUDE_CODE_PROMPT_CACHE_TTL"] == "5m" and env["CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT"] == "0"
    assert not {"ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_SMALL_FAST_MODEL",
                "CLAUDECODE"} & set(env)
    assert SIGN_IN not in json.dumps(env)


# Errors told to a Claude Code carrying its sign-in (claude_signin.go)

def test_errors_are_never_told_as_the_sign_in_refused() -> None:
    from openprogram.models.gateway.conversion import GatewayError
    refused = claude_plan.told(GatewayError(401, "authentication", "DeepSeek: invalid x-api-key"))
    assert refused.status == 502 and refused.kind == "api_error"
    assert refused.message == "DeepSeek refused OpenProgram's credential (HTTP 401): invalid API key"
    revoked = claude_plan.told(GatewayError(403, "permission", "OAuth token has been revoked"))
    assert revoked.status == 502
    other = claude_plan.told(GatewayError(400, "invalid_request", "missing x-api-key header"))
    assert other.status == 400 and other.message == "missing API key header"
    assert claude_plan.result_error({"is_error": True, "result": "Invalid API key · Please run /login"}).status == 502
    assert claude_plan.result_error({"is_error": True, "result": "You've hit your usage limit"}).status == 429

    async def events():
        yield b'event: error\ndata: {"error":{"message":"bad X-Api-Key"}}\n\n'
        yield b"event: message_stop\ndata: {}\n\n"

    async def read():
        return [chunk async for chunk in claude_plan.kept_stream(events())]
    first, second = asyncio.run(read())
    assert b"API key" in first and b"x-api-key" not in first.lower() and second.startswith(b"event: message_stop")


# Sessions kept, shelved, branched and taken back (claude_subscription_fork_test.go,
# claude_subscription_park_test.go, claude_subscription_rewind_test.go)

def _said(reply_text: str) -> dict:
    return {"role": "assistant", "content": [{"type": "text", "text": reply_text}]}


def _started(log: Path) -> list[list[str]]:
    return [line["argv"] for line in _log(log) if "argv" in line]


def test_a_fork_resumes_a_copy_of_the_session_cut_after_its_reply(plan_client, fake_claude, home) -> None:  # noqa: F811
    hi = {"role": "user", "content": "hi"}
    assert _text(plan_client.post(_base() + "/v1/messages", headers=_signed(),
                                  json=_turn("claude-opus-5-5", hi))) == "plan turn 1"
    assert _text(plan_client.post(_base() + "/v1/messages", headers=_signed(), json=_turn(
        "claude-opus-5-5", hi, _said("plan turn 1"), {"role": "user", "content": "again"}))) == "plan turn 2"
    # the same conversation, gone on from the first reply another way
    reply = plan_client.post(_base() + "/v1/messages", headers=_signed(), json=_turn(
        "claude-opus-5-5", hi, _said("plan turn 1"), {"role": "user", "content": "other"}))
    assert _text(reply) == "plan turn 2"
    first, fork = _started(fake_claude)
    sid = first[first.index("--session-id") + 1]
    copy = fork[fork.index("--resume") + 1]
    assert copy != sid
    resumed = next(line for line in _log(fake_claude) if line.get("resumed") == copy)["lines"]
    rows = [json.loads(line) for line in resumed]
    # the session as it stood after the first reply, under the copy's id
    assert [r["type"] for r in rows] == ["user", "assistant"] and rows[1]["message"]["id"] == "msg_1"
    assert {r["sessionId"] for r in rows} == {copy}
    told = [line["stdin"] for line in _log(fake_claude) if "stdin" in line][-1]
    assert told["message"]["content"] == [{"type": "text", "text": "other"}]


def test_a_run_let_go_is_shelved_and_its_session_resumed(plan_client, fake_claude, monkeypatch) -> None:
    monkeypatch.setattr(claude_plan, "IDLE_MOST", 0)  # every run let go as its turn ends
    hi = {"role": "user", "content": "hi"}
    assert _text(plan_client.post(_base() + "/v1/messages", headers=_signed(),
                                  json=_turn("claude-opus-5-5", hi))) == "plan turn 1"
    reply = plan_client.post(_base() + "/v1/messages", headers=_signed(), json=_turn(
        "claude-opus-5-5", hi, _said("plan turn 1"), {"role": "user", "content": "and again"}))
    assert _text(reply) == "plan turn 2"
    first, second = _started(fake_claude)
    assert second[second.index("--resume") + 1] == first[first.index("--session-id") + 1]
    told = [line["stdin"] for line in _log(fake_claude) if "stdin" in line][-1]
    assert told["message"]["content"] == [{"type": "text", "text": "and again"}]


def test_a_waiting_run_ended_for_memory_resumes_its_session(plan_client, fake_claude) -> None:
    import time
    hi = {"role": "user", "content": "hi"}
    assert _text(plan_client.post(_base() + "/v1/messages", headers=_signed(),
                                  json=_turn("claude-opus-5-5", hi))) == "plan turn 1"
    deadline = time.monotonic() + 10
    while not claude_plan._idle and time.monotonic() < deadline:
        time.sleep(0.02)
    assert claude_plan.end_idle() == [] and claude_plan.end_idle(60.0) == []
    [run] = claude_plan._idle.values()
    run.idle_since -= 61.0
    assert claude_plan.end_idle(60.0) == [run.sid] and run.ended
    assert _text(plan_client.post(_base() + "/v1/messages", headers=_signed(), json=_turn(
        "claude-opus-5-5", hi, _said("plan turn 1"), {"role": "user", "content": "and again"}))) == "plan turn 2"
    second = _started(fake_claude)[1]
    assert second[second.index("--resume") + 1] == run.sid


def test_a_turn_the_caller_leaves_is_taken_back(fake_claude, home) -> None:  # noqa: F811
    from openprogram.models.providers.types import Context, EventTextDelta, SimpleStreamOptions, UserMessage
    model = claude_plan.plan_model("claude-sonnet-5-5")
    plan = claude_plan.Provider()
    hi = UserMessage(content="hi", timestamp=0)
    slow = UserMessage(content="go slow", timestamp=1)

    async def go() -> str:
        first = [e async for e in plan.stream_simple(model, Context(messages=[hi]), SimpleStreamOptions())]
        said = first[-1].message
        turn = plan.stream_simple(model, Context(messages=[hi, said, slow]), SimpleStreamOptions())
        async for event in turn:
            if isinstance(event, EventTextDelta):
                break
        await turn.aclose()  # the caller went away mid-reply
        for _ in range(200):
            if any(line.get("stdin", {}).get("type") == "control_request" for line in _log(fake_claude)):
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.3)
        again = [e async for e in plan.stream_simple(model, Context(messages=[hi, said, slow]), SimpleStreamOptions())]
        return "".join(e.delta for e in again if isinstance(e, EventTextDelta))

    assert asyncio.run(go()).startswith("plan turn")
    lines = _log(fake_claude)
    assert len({line["pid"] for line in lines if "pid" in line}) == 1
    told = [line["stdin"] for line in lines if "stdin" in line]
    rewind = next(t for t in told if t.get("type") == "control_request")["request"]
    slow_told = next(t for t in told if t.get("type") == "user" and "go slow" in json.dumps(t))
    assert rewind == {"subtype": "rewind_conversation", "target_message_uuid": slow_told["uuid"],
                      "interrupt_if_running": True}


def test_a_message_told_whole_is_settled_as_one(home) -> None:  # noqa: F811
    from openprogram.models.providers.types import EventDone, EventTextDelta
    run = claude_plan.Run(claude_plan.plan_model("claude-opus-5-5"), "claude_code", [], False)
    try:
        segment = run.attach()
        for text in ("hel", "lo"):
            run._state.line({"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": text}]}})
        run._state.line({"type": "result", "subtype": "success", "is_error": False})
        items = []
        while not segment.empty():
            items.append(segment.get())
        assert "".join(e.delta for e in items if isinstance(e, EventTextDelta)) == "hello"
        assert any(isinstance(e, EventDone) for e in items)
    finally:
        run.end()
        claude_plan.end_all()


def test_cut_session_keeps_the_lines_through_the_reply(tmp_path) -> None:
    folder = tmp_path / "projects" / "-x"
    folder.mkdir(parents=True)
    rows = [{"type": "user", "uuid": "u1"}, {"type": "assistant", "uuid": "a1", "message": {"id": "m1"}},
            {"type": "assistant", "uuid": "a2", "message": {"id": "m1"}}, {"type": "user", "uuid": "u2"},
            {"type": "assistant", "uuid": "a3", "message": {"id": "m2"}}]
    (folder / "s1.jsonl").write_text("".join(json.dumps({**r, "sessionId": "s1"}, separators=(",", ":")) + "\n"
                                             for r in rows))
    try:
        new = claude_plan.cut_session(tmp_path, "s1", "m1")
        cut = [json.loads(line) for line in (folder / f"{new}.jsonl").read_text().splitlines()]
        assert [r["uuid"] for r in cut] == ["u1", "a1", "a2"] and {r["sessionId"] for r in cut} == {new}
    finally:
        claude_plan.end_all()


def test_runs_are_the_interactive_mode_unless_set_otherwise(home, monkeypatch) -> None:  # noqa: F811
    from openprogram.models.gateway.kept_picks import keep
    monkeypatch.setattr(claude_plan, "TUI_RUNS", True)
    monkeypatch.setattr("openprogram.models.gateway.claude_plan.pseudo_terminal", lambda: True)
    msgs = [claude_plan.Msg("user", [{"kind": "text", "text": "hi"}])]
    assert claude_plan.print_why("claude_code", msgs) == ""
    keep("claude_code", {"runs": "print"})
    assert claude_plan.print_why("claude_code", msgs) == "the interactive mode is turned off"
    field = next(f for f in cc.agent().fields if f.key == "runs")
    assert field.kept and [o[0] for o in field.options()] == ["print"]
    assert [o[0] for o in next(f for f in cc.agent().fields if f.key == "warmup").options()] == ["week", "all"]


def test_without_a_pseudo_terminal_the_row_says_every_run_is_p(home, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(claude_plan, "TUI_RUNS", True)
    monkeypatch.setattr("openprogram.models.gateway.claude_plan.pseudo_terminal", lambda: False)
    assert claude_plan.print_why("claude_code", []) == "no pseudo-terminal here"
    fields = {f.key: f for f in cc.agent().fields}
    # a choice between the two modes would change nothing
    assert "runs" not in fields and "warmup" in fields
    [(value, _label, note)] = fields["login"].options()
    assert value == cc.LOGIN_PLAN and "each run on your plan is claude -p" in note and "twice" in note


# The interactive mode's helper (claudetui tui_test.go, whole_test.go, screen_test.go)

def test_interactive_args_keep_the_run_and_drop_what_only_p_takes() -> None:
    from openprogram.models.gateway.claude_plan import tui
    args = tui.interactive_args(["-p", "--output-format", "stream-json", "--input-format", "stream-json",
                                 "--verbose", "--include-partial-messages", "--model", "claude-opus-5",
                                 "--tools", "WebSearch", "--dangerously-skip-permissions", "--session-id", "s"])
    assert args == ["--model", "claude-opus-5", "--tools", "WebSearch", "--session-id", "s",
                    "--permission-mode", "default", "--allowedTools", "mcp__openprogram,WebSearch", "--no-chrome"]


def test_parts_cut_by_size_breaks_and_image_names() -> None:
    from openprogram.models.gateway.claude_plan import tui
    assert [len(p) for p in tui.parts("a" * 2000)] == [780, 780, 440]
    assert tui.parts("one\ntwo\nthree\nfour") == ["one\ntwo\nthree", "\nfour"]
    # never a part that ends naming an image file: Claude Code would read it as the file
    assert tui.parts("see /tmp/x.png and more") == ["see /tmp/x.", "png and more"]


def test_a_message_is_whole_with_the_image_paths_claude_code_took() -> None:
    from openprogram.models.gateway.claude_plan import tui
    meta = {"content": [{"type": "text", "text": "[Image: source: /tmp/a.png]"}, {"type": "text", "text": "x"}]}
    taken = tui.image_sources(meta)
    assert taken == ["/tmp/a.png"]
    # the path pasted became the image: the words are the message's, the path aside
    assert tui.whole_in("look at /tmp/a.png please", 0, [("look at please", 1)], taken) == ""
    assert tui.whole_in("hello world", 0, [("hello", 0)], []).startswith("Claude Code recorded 5 of")


def test_the_screen_is_read_as_drawn() -> None:
    from openprogram.models.gateway.claude_plan import tui
    grid = tui.Grid(20, 3)
    grid.draw(b"abc\r\n\x1b[2;5Hxy")
    assert grid.text() == "abc\n    xy\n"


def test_transcript_rows_become_stream_json() -> None:
    from openprogram.models.gateway.claude_plan import tui

    class Shim:
        tap, sid = None, "s"

        def __init__(self):
            self.out, self.heard_rows, self.taken = [], [], []

        def emit(self, value):
            self.out.append(value)

        def heard(self, words, images):
            self.heard_rows.append((words, images))

        def heard_taken(self, paths):
            self.taken += paths

        def saw_row(self):
            pass

        def turn_over(self):
            pass

    shim = Shim()
    rows = tui.Translator(shim)
    rows.row(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}).encode())
    rows.row(json.dumps({"type": "user", "isMeta": True, "message": {"content": [
        {"type": "text", "text": "[Image: source: /tmp/b.png]"}]}}).encode())
    rows.row(json.dumps({"type": "assistant", "uuid": "a1", "requestId": "r1",
                         "message": {"id": "m1", "model": "claude-opus-5", "content": []}}).encode())
    rows.row(json.dumps({"type": "system", "subtype": "turn_duration"}).encode())
    assert shim.heard_rows == [("hi", 0)] and shim.taken == ["/tmp/b.png"]
    assert shim.out[0] == {"type": "assistant", "message": {"id": "m1", "model": "claude-opus-5", "content": []},
                           "uuid": "a1", "request_id": "r1"}
    assert shim.out[1] == {"type": "result", "subtype": "success", "is_error": False, "session_id": "s"}


# The warm-up (claude_warmup_test.go, codex_warmup_test.go)

USAGE = [{"type": "system"}, {"type": "result", "result": "ok", "usage_report": {"rate_limits": {"limits": [
    {"kind": "session", "percent": 0, "resets_at": None},
    {"kind": "weekly_all", "percent": 12.5, "resets_at": "2030-01-08T00:00:00Z"},
    {"kind": "weekly_scoped", "percent": 3}]}}}]


def test_usage_rows_are_read_as_windows() -> None:
    from openprogram.models.gateway.claude_plan import warm
    windows = warm.windows_of(json.dumps(USAGE))
    assert [(w.name, w.used) for w in windows] == [("5 hours", 0.0), ("7 days", 12.5)]
    from datetime import datetime, timezone
    assert windows[1].resets_at == datetime(2030, 1, 8, tzinfo=timezone.utc).timestamp()
    assert warm.windows_of(json.dumps([{"type": "result"}])) is None


def test_a_window_that_started_over_is_warmed_once() -> None:
    from openprogram.models.gateway.claude_plan import warm
    now = 1_900_000_000.0
    sent = []

    def send():
        sent.append(now)
        return ""
    idle = [warm.Window("5 hours", 5 * warm.HOUR), warm.Window("7 days", 7 * 24 * warm.HOUR)]
    # "week": the weekly window only, warmed the first time it is seen unused
    state, started, error = warm.warm_now("week", idle, {}, send, now)
    assert started == ["7 days"] and not error and len(sent) == 1 and state["7 days"]["warmed"] == now
    # running now: nothing more
    running = [idle[0], warm.Window("7 days", 7 * 24 * warm.HOUR, 1.0, now + 7 * 24 * warm.HOUR - 60)]
    state, started, _ = warm.warm_now("week", running, state, send, now + 60)
    assert started == [] and len(sent) == 1
    # "all": the 5 hours too; a failed send is tried again
    state, started, error = warm.warm_now("all", idle, {}, lambda: "Claude Code: limit", now)
    assert set(started) == {"5 hours", "7 days"} and error and state["5 hours"]["pending"]
    _, again, _ = warm.warm_now("all", idle, state, send, now + 300)
    assert set(again) == {"5 hours", "7 days"}


def test_warm_up_asks_through_the_users_own_claude(tmp_path, monkeypatch, home) -> None:  # noqa: F811
    from openprogram.models.gateway.claude_plan import warm
    log = tmp_path / "warm.log"
    fake = tmp_path / "warm_claude.py"
    fake.write_text(
        "import json, os, sys\n"
        f"open({str(log)!r}, 'a').write(json.dumps({{'argv': sys.argv[1:], 'stdin': sys.stdin.read(),"
        " 'env': dict(os.environ)}) + '\\n')\n"
        f"usage = {json.dumps(USAGE)!r}\n"
        "print(usage if '/usage' in sys.argv else json.dumps({'type': 'result', 'is_error': False, 'result': 'hi'}))\n",
        encoding="utf-8")
    script = _installed(tmp_path / "warm_claude", fake)
    monkeypatch.setattr(claude_plan, "binary", lambda: str(script))
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "opgw-gateway-key")
    assert warm.ask(None) == ""
    windows, error = warm.usage(None)
    assert not error and [w.name for w in windows] == ["5 hours", "7 days"]
    asked, read = [json.loads(line) for line in log.read_text().splitlines()]
    assert asked["argv"][asked["argv"].index("--model") + 1] == "haiku" and asked["stdin"] == "hi"
    assert "--no-session-persistence" in asked["argv"] and read["argv"][:2] == ["-p", "/usage"]
    assert "ANTHROPIC_AUTH_TOKEN" not in asked["env"]
