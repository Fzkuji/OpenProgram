"""Claude Code, Codex and ACP agents of a conversation whose folder is in a WSL distribution or on an SSH host.

``wsl.exe`` and ``ssh`` are stand-ins that run what they are given with this computer's POSIX shell, and the
agents are the stand-ins the other engine tests use, installed in the machine's ``~/.local/bin``. So the
script that starts an agent, its three streams and its end are the real ones.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import shlex
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.host import machines
from openprogram.host.machines import status
from openprogram.runtime.harnesses import machine as machine_agents
from openprogram.runtime.harnesses import models
from tests.component.host.machine_stand_in import DISTRO, KINDS, set_up, shell_folder

FAKES = Path(__file__).parent

pytestmark = pytest.mark.skipif(shell_folder() is None, reason="needs a POSIX shell")


@pytest.fixture(params=KINDS)
def there(request, tmp_path, monkeypatch):
    """A project on a machine, with conversation ``s1`` in it, and the agents installed there."""
    import openprogram.runtime.context.session_database as session_db
    import openprogram.state.store.session.session_store as session_store_module
    from openprogram.runtime.harnesses.acp import client as acp
    from openprogram.runtime.harnesses.claude_code import client as claude
    from openprogram.runtime.harnesses.codex import client as codex
    from openprogram.state.store.session.session_store import SessionStore

    box = set_up(request.param, tmp_path, monkeypatch)
    monkeypatch.setattr(claude, "settings_key", lambda: None)
    # The agents installed on this computer are not the machine's.
    # macOS has ``sh`` in /bin and most of a shell's programs in /usr/bin.
    monkeypatch.setenv("PATH", os.pathsep.join([str(shell_folder()), *(["/usr/bin"] if os.name != "nt" else [])]))
    status.forget()
    machine_agents.forget()
    models.forget()

    home = box.home
    # What the account's profile prints must not reach the agent's first line.
    (home / ".profile").write_text("printf 'Welcome to the machine'\n", encoding="utf-8")

    def install(name, fake, **environment):
        """``name`` in the machine's ``~/.local/bin``, running the stand-in ``fake``."""
        lines = [f"export {key}={shlex.quote(str(value))}" for key, value in environment.items()]
        script = home / ".local" / "bin" / name
        script.parent.mkdir(parents=True, exist_ok=True)
        python, target = (shlex.quote(str(path)) for path in (sys.executable, FAKES / fake))
        script.write_bytes("\n".join(["#!/bin/sh", *lines, f'exec {python} {target} "$@"', ""]).encode())
        script.chmod(0o755)

    sessions = SessionStore(tmp_path / "sessions")
    sessions.create_session("s1", "main")
    monkeypatch.setattr(session_db, "default_db", lambda: sessions)
    monkeypatch.setattr(session_store_module.shared, "_default_store", sessions)
    pools = [claude.Pool(), codex.ProcessPool(idle_seconds=0)]
    monkeypatch.setattr(claude, "_pool", pools[0])
    monkeypatch.setattr(codex, "_pool", pools[1])
    monkeypatch.setattr(acp, "_pools", {})
    box.install, box.sessions = install, sessions
    try:
        yield box
    finally:
        for pool in [*pools, *acp._pools.values()]:
            pool.close_all()
        models.forget()
        machine_agents.forget()
        status.forget()


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _request(model, text="hello", *, msg="m1", **values):
    return SimpleNamespace(**{
        "session_id": "s1", "user_msg_id": msg, "user_text": text, "model_override": model, "permission_mode": "bypass",
        "thinking_effort": None, "attachments": None, "branch_id": None, "agent_id": "main", "source": "web", **values})


def _run(engine, req, *, history=None, cancel=None, on_event=None, context=None):
    frames, blocks = [], []
    result = engine.run_turn(
        req=req, history=history or [], on_event=on_event or frames.append, cancel_event=cancel or threading.Event(),
        assistant_msg_id=f"{req.user_msg_id}_reply", ordered_blocks_out=blocks, execution_context=context)
    return result, blocks


def _claude(there, turns, **environment):
    log, scenario = there.tmp / "claude.log", there.tmp / "scenario.json"
    scenario.write_text(json.dumps(turns), encoding="utf-8")
    there.install("claude", "fake_claude_code.py", FAKE_CLAUDE_LOG=log, FAKE_CLAUDE_SCENARIO=scenario,
                  FAKE_CLAUDE_STATE=there.tmp / "turns", **environment)
    from openprogram.runtime.harnesses.claude_code.engine import ClaudeCodeEngine
    return ClaudeCodeEngine(), lambda: _rows(log)


def _says(text):
    return [{"send": {"type": "assistant", "uuid": f"u-{text}", "parent_tool_use_id": None,
                      "message": {"id": f"msg-{text}", "content": [{"type": "text", "text": text}]}}}]


def _same(path, folder: Path) -> bool:
    return os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.realpath(folder))


HISTORY = [{"id": "m1", "role": "user", "content": "hello"}, {"id": "m1_reply", "role": "assistant", "content": "hi"}]


def test_claude_code_runs_in_the_folder_there_and_resumes(there):
    engine, log = _claude(there, [_says("one"), _says("two $HOME \"quoted\" 世界")])
    (text, _usage, _calls), _ = _run(engine, _request("claude-code-harness/default"))
    assert text == "one"
    started = next(row for row in log() if "--session-id" in row.get("argv", []))
    assert _same(started["cwd"], there.folder)
    session = started["argv"][started["argv"].index("--session-id") + 1]
    record = there.sessions.get_session("s1")["harness_threads"]["claude-code-harness"]["main"]
    assert (record["thread_id"], record["machine"], record["cwd"]) == (session, "box", there.project.path)

    (text, _usage, _calls), _ = _run(engine, _request("claude-code-harness/default", "$PATH 'x'", msg="m2"), history=HISTORY)
    assert text == "two $HOME \"quoted\" 世界"
    resumed = [row for row in log() if "--resume" in row.get("argv", [])]
    assert len(resumed) == 1 and session in resumed[0]["argv"]
    said = [row["in"]["message"]["content"][0]["text"] for row in log() if row.get("in", {}).get("type") == "user"]
    assert said == ["hello", "$PATH 'x'"]


def test_a_missing_agent_names_the_command_that_installs_it(there):
    from openprogram.models.providers.failures.errors import LLMError
    from openprogram.runtime.harnesses.claude_code.engine import ClaudeCodeEngine
    from openprogram.runtime.harnesses.codex.engine import CodexEngine

    with pytest.raises(LLMError, match=r"Claude Code is not installed on The box\. Run `curl .*install\.sh \| bash` there"):
        _run(ClaudeCodeEngine(), _request("claude-code-harness/default"))
    with pytest.raises(LLMError, match="Codex is not installed on The box. Run `npm install -g @openai/codex` there"):
        _run(CodexEngine(), _request("codex-harness/default"))
    # Installed in a terminal since: the next message finds it.
    engine, _log = _claude(there, [_says("here now")])
    time.sleep(0.05)  # Windows' monotonic clock moves in steps of 16 ms
    machine_agents.MISSING_SECONDS, kept = 0.0, machine_agents.MISSING_SECONDS
    try:
        assert _run(engine, _request("claude-code-harness/default"))[0][0] == "here now"
    finally:
        machine_agents.MISSING_SECONDS = kept


def test_a_machine_that_does_not_answer_is_named(there):
    from openprogram.models.providers.failures.errors import LLMError
    from openprogram.runtime.harnesses.claude_code.engine import ClaudeCodeEngine
    if there.method == "wsl":
        pytest.skip("a stopped distribution starts with the first command")
    there.state.up = False
    with pytest.raises(LLMError, match="machine box cannot be reached: .*Connection refused"):
        _run(ClaudeCodeEngine(), _request("claude-code-harness/default"))
    rows = {row["id"]: row for row in models.list_harnesses(machine=there.machine())}
    assert rows["codex"]["error"] == "unreachable" and "Connection refused" in rows["codex"]["detail"]


def test_a_folder_that_is_gone_is_named(there):
    from openprogram.models.providers.failures.errors import LLMError
    engine, log = _claude(there, [_says("one")])
    there.folder.rename(there.home / "moved")
    with pytest.raises(LLMError, match="The folder .*/my app is not there"):
        _run(engine, _request("claude-code-harness/default"))
    assert not [row for row in log() if "--session-id" in row.get("argv", [])]


@pytest.mark.skipif(os.name == "nt", reason="the stand-in's shell does not see the Windows programs it starts; "
                                            "test_machine_program.py ends programs it does see")
def test_stop_ends_the_turn_and_what_it_left_running(there):
    """An agent that ignores Stop is ended on its machine, with the commands it started."""
    from openprogram.runtime.harnesses.claude_code import engine as engine_module
    engine, log = _claude(there, [[
        {"background": {"type": "system", "subtype": "task_started", "task_id": "b1", "description": "server"}},
        {"sleep": 60}]])
    cancel = threading.Event()
    grace, engine_module.CANCEL_GRACE_SECONDS = engine_module.CANCEL_GRACE_SECONDS, 0.5

    def stop():
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not any("background" in row for row in log()):
            time.sleep(0.05)
        cancel.set()

    threading.Thread(target=stop, daemon=True).start()
    try:
        (text, _usage, _calls), _ = _run(engine, _request("claude-code-harness/default"), cancel=cancel)
    finally:
        engine_module.CANCEL_GRACE_SECONDS = grace
    assert "Still running in the background" in text or text == ""
    from openprogram.host._platform.processes import process_alive
    [child] = [row["background"] for row in log() if "background" in row]
    deadline = time.monotonic() + 10
    while process_alive(child) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not process_alive(child)


def test_codex_runs_there_and_an_image_goes_with_the_message(there):
    from openprogram.runtime.harnesses.codex.engine import CodexEngine
    log, scenario = there.tmp / "codex.log", there.tmp / "codex.json"
    scenario.write_text(json.dumps([[], []]), encoding="utf-8")
    there.install("codex", "fake_codex_app_server.py", FAKE_CODEX_LOG=log, FAKE_CODEX_SCENARIO=scenario,
                  FAKE_CODEX_STATE=there.tmp / "codex-turns")
    picture = there.tmp / "shot.png"
    picture.write_bytes(b"\x89PNG")
    _run(CodexEngine(), _request("codex-harness/default", attachments=[
        {"type": "image", "path": str(picture), "media_type": "image/png"}]))
    [start] = [row for row in _rows(log) if row["dir"] == "in" and row.get("method") == "thread/start"]
    assert start["params"]["cwd"] == there.project.path
    [turn] = [row for row in _rows(log) if row["dir"] == "in" and row.get("method") == "turn/start"]
    assert turn["params"]["input"][-1] == {"type": "image", "url": "data:image/png;base64,iVBORw=="}
    _run(CodexEngine(), _request("codex-harness/default", msg="m2"), history=HISTORY)
    assert [row for row in _rows(log) if row["dir"] == "in" and row.get("method") == "thread/resume"]


def _acp(there, name, prompts, **what):
    log, script = there.tmp / f"{name}.log", there.tmp / f"{name}.json"
    script.write_text(json.dumps({"capabilities": {"loadSession": True}, **what, "prompts": prompts}), encoding="utf-8")
    there.install(name, "fake_acp_agent.py", FAKE_ACP_LOG=log, FAKE_ACP_SCRIPT=script)
    return lambda method: [row for row in _rows(log) if row["dir"] == "in" and row.get("method") == method]


def _chunk(text):
    return [{"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}]


@pytest.mark.parametrize("name, harness, arguments", [
    ("opencode", "opencode", ["acp"]), ("gemini", "gemini-cli", ["--acp"]), ("hermes", "hermes", ["acp"])])
def test_acp_agents_run_there(there, name, harness, arguments):
    from openprogram.runtime.harnesses import engine_for
    log = _acp(there, name, [_chunk("one"), _chunk("two")])
    engine = engine_for(f"{harness}-harness")
    assert _run(engine, _request(f"{harness}-harness/default"))[0][0] == "one"
    [opened] = log("session/new")
    assert opened["params"]["cwd"] == there.project.path and opened["argv"] == arguments
    assert _run(engine, _request(f"{harness}-harness/default", msg="m2"), history=HISTORY)[0][0] == "two"
    assert len(log("session/load")) == 1 and len(log("session/new")) == 1


def test_a_refused_sign_in_names_the_machine(there):
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    from openprogram.runtime.harnesses import engine_for
    _acp(there, "opencode", [], signed_in=False)
    with pytest.raises(LLMError, match="Run `opencode auth login` on The box, then send the message again") as failed:
        _run(engine_for("opencode-harness"), _request("opencode-harness/default"))
    assert failed.value.reason == ErrorReason.AUTHENTICATION
    [row] = [row for row in models.list_harnesses(machine=there.machine()) if row["id"] == "opencode"]
    assert row["installed"] and not row["signedIn"]
    assert row["setup"]["signIn"] == "opencode auth login" and row["setup"]["machine"] == "The box"


def test_the_listing_is_of_that_machine(there):
    _claude(there, [], FAKE_CLAUDE_ACCOUNT=there.tmp / "accounts.json")
    (there.tmp / "accounts.json").write_text(json.dumps({"": {"subscriptionType": "max"}}), encoding="utf-8")
    rows = {row["id"]: row for row in models.list_harnesses(machine=there.machine())}
    assert rows["claude-code"]["installed"] and rows["claude-code"]["signedIn"] and rows["claude-code"]["models"]
    assert rows["claude-code"]["gateway"] is (there.method == "wsl")
    connect = f"wsl -d {DISTRO}" if there.method == "wsl" else "ssh me@devbox"
    assert not rows["codex"]["installed"] and rows["codex"]["setup"]["connect"] == connect
    assert rows["codex"]["setup"]["install"] == "npm install -g @openai/codex"
    assert rows["antigravity"]["error"] == "this_computer_only"
    # The reading of this computer is another one.
    assert models.cached_harness("claude-code-harness", there.machine())["installed"]
    assert models.harness_model("claude-code-harness", "default", there.machine())


def test_the_models_of_an_agent_there_are_listed_as_soon_as_it_was_asked(there):
    from openprogram.runtime.harnesses.acp import client
    offered = {"id": "model", "category": "model", "type": "select", "currentValue": "m1",
               "options": [{"value": "m1", "name": "One"}, {"value": "m2", "name": "Two"}]}
    _acp(there, "opencode", [], capabilities={"sessionCapabilities": {"delete": {}}}, session={"configOptions": [offered]})
    machine = there.machine()
    listed = lambda: [row["id"] for row in models.read_harness("opencode", machine=machine)["models"]]  # noqa: E731
    assert listed() == ["default"], "nobody asked it yet"
    client.check("opencode", machine)
    assert listed() == ["m1", "m2"], "at once, not when the reading is old"


def test_what_is_known_of_an_agent_there_goes_with_its_command(there):
    """An added agent whose command changes, or that is removed, is another program on every machine."""
    from openprogram.runtime.harnesses.acp import client
    _acp(there, "opencode", [])
    machine = there.machine()
    for agent in ("opencode", "opencode-2"):
        client._cache_file(f"{agent}@{machine.id}").write_text('[{"id": "m1"}]', encoding="utf-8")
        client.note_status(f"{agent}@{machine.id}", state="unauthenticated", lists=False, sign_in={})
    known = lambda: models.read_harness("opencode", machine=machine)  # noqa: E731
    assert [row["id"] for row in known()["models"]] == ["m1"] and not known()["signedIn"]
    client.forget_kept("opencode")
    assert [row["id"] for row in known()["models"]] == ["default"] and known()["signedIn"]
    assert client.saved_status(f"opencode-2@{machine.id}") and client.saved_models(f"opencode-2@{machine.id}")


def test_a_session_kept_on_another_machine_is_not_resumed(there):
    engine, log = _claude(there, [_says("one")])
    from openprogram.runtime.harnesses import handoff
    handoff.write_record(there.sessions, "s1", "claude-code-harness", "main",
                         {"thread_id": "here", "seen": "m1_reply", "cwd": str(there.tmp)})
    _run(engine, _request("claude-code-harness/default", "go on", msg="m2"), history=HISTORY)
    [started] = [row for row in log() if "--session-id" in row.get("argv", [])]
    assert "--resume" not in started["argv"]
    [said] = [row["in"]["message"]["content"][0]["text"] for row in log() if row.get("in", {}).get("type") == "user"]
    assert "<conversation_so_far>" in said and said.endswith("go on")


def test_an_attached_file_is_named_by_its_path_there(there):
    from openprogram.state.messages.attachment_markers import format_marker
    engine, log = _claude(there, [_says("one")])
    notes = there.tmp / "my notes.txt"
    notes.write_bytes(b"text")
    _run(engine, _request("claude-code-harness/default", f"read {format_marker('my notes.txt', notes, 4)}"))
    [said] = [row["in"]["message"]["content"][0]["text"] for row in log() if row.get("in", {}).get("type") == "user"]
    if there.method == "ssh":
        [copy] = (there.home / ".cache" / "openprogram" / "attachments").glob("*/my notes.txt")
        assert copy.read_bytes() == b"text"
        assert said.endswith(f"/.cache/openprogram/attachments/{copy.parent.name}/my notes.txt")
    elif os.name == "nt":
        assert said.startswith("read /mnt/")


def test_a_copy_nobody_attached_for_a_month_is_removed(there, monkeypatch):
    monkeypatch.setattr(machine_agents, "_tidied", {})
    copies = there.home / ".cache" / "openprogram" / "attachments"
    month = time.time() - 40 * 86400

    def old(folder: str) -> Path:
        path = copies / folder / "a b.txt"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"old")
        os.utime(path, (month, month))
        return path

    gone, private = old("0123"), old("private-ab/0123")
    note = there.tmp / "note.txt"
    note.write_bytes(b"new")
    copy = machine_agents.path_there(there.machine(), str(note))
    if there.method == "wsl":
        assert gone.exists()  # nothing is copied to a distribution
        return
    assert not gone.parent.exists() and private.exists()
    [kept] = copies.glob("*/note.txt")
    assert copy.endswith(f"/{kept.parent.name}/note.txt")
    os.utime(kept, (month, month))
    assert machine_agents.path_there(there.machine(), str(note)) == copy
    assert kept.stat().st_mtime > month + 86400, "attached again, it is kept another month"


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_a_file_sent_while_the_turn_runs_is_copied_too(there, monkeypatch, agent):
    from openprogram.runtime.conversation.turn_runtime import loop_runner
    from openprogram.state.messages.attachment_markers import format_marker
    spec = there.tmp / "spec.pdf"
    spec.write_bytes(b"pdf")
    waiting: list[dict] = [{"command_id": "c1"}]
    context = {"safe_point_hook": SimpleNamespace(take_open_steers=lambda: None), "steer_inputs": waiting}

    def source(_req, **_kwargs):
        shown = {"type": "user_message", "msg_id": "steer1", "content": f"use {format_marker('spec.pdf', spec, 3)}",
                 "timestamp": 1.0, "command_id": "c1", "steering": True}

        async def take():
            waiting.clear()
            return [SimpleNamespace(recorded_as="steer1")]
        return take, {"steer1": shown}

    monkeypatch.setattr(loop_runner, "_steering_source", source)
    if agent == "claude":
        began = {"send": {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "msg-two"}}}}
        engine, log = _claude(there, [[{"sleep": 0.6}, *_says("one")], [began, *_says("two")]])
        _run(engine, _request("claude-code-harness/default"), context=context)
        said = [row["in"]["message"]["content"][0]["text"] for row in log() if row.get("in", {}).get("type") == "user"][-1]
    else:
        from openprogram.runtime.harnesses.codex.engine import CodexEngine
        log, scenario = there.tmp / "codex.log", there.tmp / "codex.json"
        scenario.write_text(json.dumps([[{"wait_for": "turn/steer"}]]), encoding="utf-8")
        there.install("codex", "fake_codex_app_server.py", FAKE_CODEX_LOG=log, FAKE_CODEX_SCENARIO=scenario,
                      FAKE_CODEX_STATE=there.tmp / "codex-turns")
        _run(CodexEngine(), _request("codex-harness/default"), context=context)
        [steer] = [row for row in _rows(log) if row["dir"] == "in" and row.get("method") == "turn/steer"]
        said = steer["params"]["input"][0]["text"]
    assert said.startswith("use /") and "[attachment" not in said
    if there.method == "ssh":
        [copy] = (there.home / ".cache" / "openprogram" / "attachments").glob("*/spec.pdf")
        assert copy.read_bytes() == b"pdf" and said.endswith(f"/{copy.parent.name}/spec.pdf")


def test_the_persons_settings_there_are_replaced_whole_or_not_at_all(there):
    from openprogram.runtime.harnesses.claude_code.engine import ClaudeTurn
    settings = there.home / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text('{"model": "a", "theme": "dark"}', encoding="utf-8")
    turn = ClaudeTurn.__new__(ClaudeTurn)
    turn.machine = there.machine()
    file = turn._users_settings()
    assert file["read"]() == {"model": "a", "theme": "dark"}
    file["write"]('{"model": "b"}')
    assert settings.read_text(encoding="utf-8") == '{"model": "b"}'
    assert file["read"]() == {"model": "b"}
    settings.write_text('{"model": "c"}', encoding="utf-8")  # changed since it was read
    with pytest.raises(OSError):
        file["write"]('{"model": "a"}')
    assert settings.read_text(encoding="utf-8") == '{"model": "c"}'


def test_files_copied_for_a_private_chat_go_with_it(there):
    from openprogram.interfaces.server.server_runtime import private_chats
    from openprogram.state.messages.attachment_markers import format_marker
    engine, _log = _claude(there, [_says("one")])
    notes = there.tmp / "my notes.txt"
    notes.write_bytes(b"text")
    there.sessions.update_session("s1", private=True)
    _run(engine, _request("claude-code-harness/default", f"read {format_marker('my notes.txt', notes, 4)}"))
    copies = there.home / ".cache" / "openprogram" / "attachments"
    assert len(list(copies.glob("private-*/*/my notes.txt"))) == (1 if there.method == "ssh" else 0)
    (copies / "0123").mkdir(parents=True)
    rows = private_chats.engine_sessions("s1")
    [copied] = [row for row in rows if row[0] == "copied-files"]
    assert copied[3] == "box" and any(row[0] == "claude-code" and row[3] == "box" for row in rows)
    assert private_chats._remove_session(*copied) is True
    assert [entry.name for entry in copies.iterdir()] == ["0123"], "what other conversations use stays"


def test_openprograms_models_reach_the_agent_through_the_gateway(there, monkeypatch):
    from openprogram.models.gateway.agents import wsl as wsl_agents
    from openprogram.models.providers.failures.errors import LLMError
    engine, log = _claude(there, [_says("one")])
    monkeypatch.setattr("openprogram.models.gateway.agents.claude_code.claude_code_env",
                        lambda ref, tiers, base_url, token: {"ANTHROPIC_BASE_URL": base_url, "ANTHROPIC_AUTH_TOKEN": token})
    monkeypatch.setattr("openprogram.models.gateway.keys.token_for", lambda name: "secret-key")
    request = _request("claude-code-harness/openprogram:openai/gpt-x")
    if there.method == "ssh":
        with pytest.raises(LLMError, match="The box does not reach OpenProgram on this computer"):
            _run(engine, request)
        return
    distro = wsl_agents.Distro(name=DISTRO, home="/home/me", root="x", net="nat", gateway="172.17.32.1")
    monkeypatch.setattr(wsl_agents, "look", lambda name: distro)
    monkeypatch.setattr(wsl_agents, "reach", lambda name, base: (True, True))
    monkeypatch.setattr("openprogram.models.gateway.agents.wsl_net.host", lambda gateway, net: gateway)
    assert _run(engine, request)[0][0] == "one"
    [started] = [row for row in log() if "--session-id" in row.get("argv", [])]
    settings = Path(started["argv"][started["argv"].index("--settings") + 1])
    [written] = (there.home / ".cache" / "openprogram" / "claude-launch").iterdir()
    assert settings.name == written.name
    env = json.loads(written.read_text(encoding="utf-8"))["env"]
    assert env["ANTHROPIC_BASE_URL"].startswith("http://172.17.32.1:") and env["ANTHROPIC_AUTH_TOKEN"] == "secret-key"
    assert "secret-key" not in json.dumps(started["argv"])


def test_the_agent_tool_offers_what_is_installed_there(there, monkeypatch):
    tool = importlib.import_module("openprogram.programs.tools.agents.agent.agent.agent")
    monkeypatch.setattr(tool, "_project_machine", there.machine)
    # Nobody looked yet: the agents that can run there are offered, and none that cannot.
    offered = {row[0]: row[2] for row in tool.outside_roster()}
    assert {"codex", "claude-code"} <= set(offered) and "antigravity" not in offered
    assert "on The box" in offered["codex"] and "on this computer" not in offered["codex"]

    _claude(there, [])
    assert tool.outside_helper("claude code") == tool.OUTSIDE_HELPERS["claude-code"][1]
    refused = tool.outside_helper("codex")
    assert "Codex is not installed on The box" in refused and "npm install -g @openai/codex" in refused
    assert "runs on this computer only" in tool.outside_helper("antigravity")
    assert [row[0] for row in tool.outside_roster()] == ["claude-code"]


def test_manage_session_checks_the_harness_there(there, monkeypatch):
    tool = importlib.import_module("openprogram.programs.tools.agents.send_message.manage_session.manage_session")
    _claude(there, [])
    monkeypatch.setattr(tool, "current_session_id", lambda: "s1")
    listed = tool._action_harnesses(False)
    assert "on The box, where this conversation's project is" in listed
    assert "antigravity (Antigravity) [this_computer_only]" in listed
    assert tool._validate_harness_choice("claude-code", "s1")[1] is None
    assert "'codex' is not installed on The box" in tool._validate_harness_choice("codex", "s1")[1]
    assert "runs on this computer only" in tool._validate_harness_choice("antigravity", "s1")[1]


def test_the_command_line_shows_what_to_run_there(there, capsys):
    from openprogram.interfaces.cli.commands.capabilities.harnesses import dispatch_harnesses

    def asked(verb, **given):
        args = SimpleNamespace(**{"harnesses_verb": verb, "machine": "box", "json": False, "refresh": False, **given})
        code = dispatch_harnesses(args, None)
        said = capsys.readouterr()
        return code, said.out + said.err

    connect = f"wsl -d {DISTRO}" if there.method == "wsl" else "ssh me@devbox"
    code, said = asked("show", harness_id="codex")
    assert code == 0 and "Installed:  False" in said
    assert f"Connect:    {connect}\nInstall:    npm install -g @openai/codex\nSign in:    codex login" in said
    code, said = asked("check", harness_id="codex")
    assert code == 1 and "Codex is not installed on The box." in said and connect in said
    code, said = asked("list")
    assert code == 0 and "harnesses show codex --machine box" in said
    code, said = asked("list", machine="nowhere")
    assert code == 1 and "There is no machine 'nowhere'" in said


def test_an_update_is_left_to_the_person_there(there):
    import asyncio

    from openprogram.interfaces.server.websocket_actions.harnesses import ACTIONS
    sent = []

    class Socket:
        async def send_text(self, text):
            sent.append(json.loads(text)["data"])

    asyncio.run(ACTIONS["update_harness"](Socket(), {"harness": "codex", "session_id": "s1"}))
    assert (sent[0]["ok"], sent[0]["error"]) == (False, "Update it in a terminal on The box.")
    asyncio.run(ACTIONS["check_harness"](Socket(), {"harness": "codex", "session_id": "s1"}))
    assert sent[1]["harness"]["setup"]["machine"] == "The box"


def test_a_spent_plan_there_is_not_read_from_this_computers_codex(monkeypatch):
    from openprogram.runtime.harnesses.codex import client, rate_limits

    monkeypatch.setitem(rate_limits._last, client.codex_home(None), {
        "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": time.time() + 600}})
    here = SimpleNamespace(env=None)
    other = SimpleNamespace(env=None, program=SimpleNamespace(backend=SimpleNamespace(machine_id="box")))
    assert rate_limits.spent_plan(here)["resets_at"] and not rate_limits.spent_plan(other)["resets_at"]


def test_a_refused_machine_says_why_as_a_code(there):
    from openprogram.interfaces.server.websocket_actions.harnesses import _list

    machines.set_enabled("box", False)
    answer = _list({"project_id": there.project.id})
    assert answer["harnesses"] == [] and "switched off" in answer["machine_error"]
    assert (answer["machine_error_code"], answer["machine_name"]) == ("switched_off", "The box")
    machines.delete_machine("box")
    assert _list({"project_id": there.project.id})["machine_error_code"] == "removed"


def test_a_rewind_says_what_ran_there_or_in_another_agent(there):
    """No scan looks for the files a command there changed, nor for those an agent's own tools changed."""
    from openprogram.programs.tools.files.bash.bash import bash
    from openprogram.runtime.harnesses.execution import _note_own_tools
    from openprogram.state.store import _current_turn_id, _store
    from openprogram.state.store.snapshot.checkpoint import helpers
    from openprogram.state.store.snapshot.checkpoint.prompt_checkpoints import PromptCheckpoints

    store = there.sessions
    folder = store._session_dir("s1")
    helpers.capture_prompt_checkpoint(store, "s1", "u1", "a1")
    marks = [(_store, _store.set(SimpleNamespace(session_id="s1", store=store))),
             (_current_turn_id, _current_turn_id.set("a1"))]
    environment = machines.bind_turn_environment(there.machine())
    try:
        _note_own_tools([{"type": "text", "text": "hi"}, {"type": "tool", "tool": "Read"}])
        assert PromptCheckpoints(folder).shell_gaps(["u1"]) == ([], [])
        asyncio.run(bash.execute("call", {"command": "echo changed > a.txt", "workdir": there.project.path}, None, None))
        assert (there.folder / "a.txt").exists()
        assert PromptCheckpoints(folder).shell_gaps(["u1"]) == (["other_machine"], [])
        _note_own_tools([{"type": "tool", "tool": "Edit"}])
        assert PromptCheckpoints(folder).shell_gaps(["u1"]) == (["other_machine", "third_party_agent"], [])
    finally:
        machines.reset_turn_environment(environment)
        for variable, mark in marks:
            variable.reset(mark)


def _kept(home: Path, *names: str) -> None:
    for name in names:
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text("{}\n", encoding="utf-8")


def test_a_private_chat_leaves_nothing_in_the_agent_there(there, monkeypatch):
    from openprogram.runtime.harnesses import session_removal

    monkeypatch.setattr(session_removal, "_cache_file", lambda: there.tmp / "offers.json")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    monkeypatch.setenv("CODEX_HOME", "")
    mine, sub, other = (f"0199aaaa-0000-7000-8000-00000000000{n}" for n in (1, 2, 3))
    claude, codex, day = ".claude/projects/-home-me", ".codex/sessions/2026/12/24", "rollout-2026-12-24T10-00-00"
    gone = [f"{claude}/{mine}.jsonl", f"{claude}/{mine}/subagents/a.jsonl", f".claude/todos/{mine}-agent.json",
            f"{codex}/{day}-{mine}.jsonl", f"{codex}/{day}-{sub}.jsonl"]
    kept = [f"{claude}/{other}.jsonl", f"{codex}/{day}-{other}.jsonl"]
    _kept(there.home, *gone, *kept)
    (there.home / codex / f"{day}-{sub}.jsonl").write_text(
        json.dumps({"payload": {"source": {"subagent": {"thread_spawn": {"parent_thread_id": mine}}}}},
                   separators=(",", ":")) + "\n", encoding="utf-8")
    (there.home / codex / f"{day}-{other}.jsonl").write_text(
        "{}\n" + json.dumps({"parent_thread_id": mine}) + "\n", encoding="utf-8")
    assert session_removal.remove("claude-code-harness", mine, None, "box") is True
    assert session_removal.remove("codex-harness", mine, None, "box") is True
    assert [name for name in gone if (there.home / name).exists()] == []
    assert [name for name in kept if not (there.home / name).exists()] == []
    assert session_removal.remove("codex-harness", "../../x", None, "box") is True, "no name of a file it keeps"
    assert (there.home / kept[1]).exists()

    # An agent with a command of its own, in the folder of the session; one without a way says that its copy stays.
    script = there.home / ".local" / "bin" / "opencode"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_bytes(b'#!/bin/sh\ncase "$1" in session) echo "$PWD $*" >> "$HOME/said";; *) exit 1;; esac\n')
    script.chmod(0o755)
    assert session_removal.remove("opencode-harness", "ses_1", str(there.project.path), "box") is True
    assert (there.home / "said").read_text(encoding="utf-8").strip().endswith("my app session delete ses_1")
    assert session_removal.keeps_copy("goose-harness", "box") and not session_removal.keeps_copy("codex-harness", "box")
    assert not session_removal.keeps_copy("grok-harness", "box")

    # A machine that does not answer is asked again later; one that is gone from the devices is not.
    there.state.up = False
    monkeypatch.setattr("openprogram.host.backend.wsl.distributions", lambda: [])
    assert session_removal.remove("codex-harness", mine, None, "box") is False
    assert session_removal.remove("codex-harness", mine, None, "removed-box") is True


def test_a_profile_that_waits_does_not_hold_the_search(there, monkeypatch):
    _claude(there, [])
    (there.home / ".profile").write_text("case $- in *i*) trap '' TERM; sleep 60;; esac\n", encoding="utf-8")
    monkeypatch.setattr(machine_agents, "_SEARCH", machine_agents._SEARCH.replace("limit 15", "limit 2"))
    started = time.monotonic()
    assert machine_agents.find(there.machine(), "claude-code")
    assert time.monotonic() - started < 40
