"""Codex's profile wiring, subagent and memory models, background compaction,
the keys that hold its compaction, and the Codex app's error page after its
app-server ended, after yetone/magpie's ``codex_profile_test.go``,
``codex_memories_test.go``, ``codex_async_test.go``,
``codex_compact_held_test.go`` and ``codex_app_crash_test.go`` (MIT)."""
from __future__ import annotations

import os
import subprocess
import sys
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path

import pytest

from openprogram.models.gateway.agents import codex as codex_agent, shellfn
from tests.support.started_command import command_file


@pytest.fixture
def homes(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url", lambda stable=False: "http://127.0.0.1:18100")
    (tmp_path / "codex").mkdir()
    from openprogram.models.gateway.codex import app as codex_app
    monkeypatch.setattr(codex_app, "base_instructions", lambda _versions: "You are Codex.")
    monkeypatch.setattr(codex_app, "restart_app", lambda home: None)
    monkeypatch.setattr(codex_app, "chatgpt_signed_in", lambda home: (False, True))
    monkeypatch.setattr(codex_app, "move_history", lambda *a: 0)
    monkeypatch.setattr("openprogram.models.gateway.conversion.enabled_model_refs", lambda: [
        {"id": "deepseek/deepseek-chat", "name": "DeepSeek Chat", "provider": "deepseek", "context_window": 128000},
        {"id": "openrouter/x", "name": "X", "provider": "openrouter", "context_window": None},
    ])
    monkeypatch.setattr(codex_agent, "codex_readers", lambda: [codex_agent.CodexReader("cli", "0.170.0")])
    return tmp_path


def _toml(path):
    return tomllib.loads(path.read_text())


# Profiles (codex_profile_test.go)

def test_profile_only_leaves_config_toml_alone(homes) -> None:
    from openprogram.models.gateway.agents import engine
    config = homes / "codex" / "config.toml"
    mine = '# mine\nmodel = "gpt-5.5"\n'
    config.write_text(mine)
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "scope": "profile"})
    profile = homes / "codex" / "openprogram.config.toml"
    doc = _toml(profile)
    assert doc["model_provider"] == "openprogram" and doc["model"] == "deepseek/deepseek-chat"
    assert doc["model_catalog_json"] == "openprogram-models.json"
    assert doc["model_providers"]["openprogram"]["base_url"].endswith("/gateway/openai/v1")
    assert (homes / "codex" / "openprogram-models.json").is_file()
    assert config.read_text() == mine
    # a switch of model touches the profile only
    engine.connect("codex", {"model": "openrouter/x", "scope": "profile"})
    assert _toml(profile)["model"] == "openrouter/x" and config.read_text() == mine
    assert "codex -p openprogram" in engine.status("codex")["notice"]
    engine.disconnect("codex")
    assert not profile.exists() and not (homes / "codex" / "openprogram-models.json").exists()
    assert config.read_text() == mine


def test_scope_waits_for_disconnect(homes) -> None:
    from openprogram.models.gateway.agents import engine
    config = homes / "codex" / "config.toml"
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    assert _toml(config)["model_provider"] == "openprogram"
    with pytest.raises(engine.AgentConfigError, match="turn Codex off"):
        engine.connect("codex", {"model": "deepseek/deepseek-chat", "scope": "profile"})
    assert not (homes / "codex" / "openprogram.config.toml").exists()
    engine.disconnect("codex")
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "scope": "profile"})
    assert (homes / "codex" / "openprogram.config.toml").exists()
    assert codex_agent.agent().field("scope") is None
    assert all(f["key"] != "scope" for f in engine.status("codex")["fields"])


# Subagent and memory models (codex_memories_test.go)

def test_memories_and_subagent_models(homes) -> None:
    from openprogram.models.gateway.agents import engine
    config = homes / "codex" / "config.toml"
    config.write_text('[memories]\nuse_memories = true\n\n[agents.reviewer]\ndescription = "reviews"\n')
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "memories": "openrouter/x", "subagent": "openrouter/x"})
    doc = _toml(config)
    assert doc["memories"] == {"use_memories": True, "extract_model": "openrouter/x", "consolidation_model": "openrouter/x"}
    assert doc["agents"]["default_subagent_model"] == "openrouter/x"
    assert doc["agents"]["reviewer"] == {"description": "reviews"}
    # Default takes them out, the user's other [memories] settings kept
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    doc = _toml(config)
    assert doc["memories"] == {"use_memories": True} and "default_subagent_model" not in doc["agents"]
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "memories": "openrouter/x"})
    engine.disconnect("codex")
    doc = _toml(config)
    assert doc["memories"] == {"use_memories": True} and doc["agents"] == {"reviewer": {"description": "reviews"}}


def test_memories_unwire_puts_back_the_users(homes) -> None:
    from openprogram.models.gateway.agents import engine
    config = homes / "codex" / "config.toml"
    config.write_text('[memories]\nextract_model = "gpt-5.6-luna"\n')
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "memories": "openrouter/x"})
    assert _toml(config)["memories"]["extract_model"] == "openrouter/x"
    engine.disconnect("codex")
    assert _toml(config)["memories"] == {"extract_model": "gpt-5.6-luna"}


def test_a_model_leaving_moves_a_subagent_not_the_scope(homes, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine, lifecycle
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "subagent": "openrouter/x", "scope": ""})
    moves = lifecycle.reseat(["deepseek/deepseek-chat"])
    assert [(m.field, m.to) for m in moves] == [("subagent", "")]
    assert "default_subagent_model" not in _toml(homes / "codex" / "config.toml").get("agents", {})


# Background compaction (codex_async_test.go)

def test_async_compaction_written_and_taken_out(homes) -> None:
    from openprogram.models.gateway.agents import engine
    config = homes / "codex" / "config.toml"
    config.write_text('model = "gpt-5.5"\n')
    on = {"async": "50"}
    engine.connect("codex", {"model": "deepseek/deepseek-chat", **on})
    doc = _toml(config)
    assert doc["features"]["async_compaction"] == {"enabled": True, "model_async_compact_threshold_percent": 50}
    assert doc["model_providers"]["openprogram"]["capabilities"] == {"remote_compaction": "v2"}
    # a model switch writing the table again keeps it
    engine.connect("codex", {"model": "openrouter/x", **on})
    assert _toml(config)["features"]["async_compaction"]["enabled"] is True
    # off takes all of it out again
    engine.connect("codex", {"model": "openrouter/x"})
    doc = _toml(config)
    assert "features" not in doc and "capabilities" not in doc["model_providers"]["openprogram"]
    engine.disconnect("codex")
    assert _toml(config)["model"] == "gpt-5.5"


def test_async_compaction_keeps_the_users(homes) -> None:
    from openprogram.models.gateway.agents import engine
    config = homes / "codex" / "config.toml"
    config.write_text("[features]\nasync_compaction = true\n")
    # the user's own feature gets the capability, the option off
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    doc = _toml(config)
    assert doc["features"]["async_compaction"] is True
    assert doc["model_providers"]["openprogram"]["capabilities"] == {"remote_compaction": "v2"}
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "async": "on"})
    assert _toml(config)["features"]["async_compaction"] is True  # never written over
    engine.disconnect("codex")
    assert _toml(config)["features"] == {"async_compaction": True}


def test_async_compaction_keeps_users_capability(homes) -> None:
    from openprogram.models.gateway.agents import engine
    config = homes / "codex" / "config.toml"
    config.write_text('[model_providers.openprogram]\ncapabilities = { remote_compaction = "v1" }\n')
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "async": "on"})
    assert _toml(config)["model_providers"]["openprogram"]["capabilities"] == {"remote_compaction": "v1"}


def test_old_codex_gets_the_bare_key(homes, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine
    config = homes / "codex" / "config.toml"
    monkeypatch.setattr(codex_agent, "codex_readers", lambda: [codex_agent.CodexReader("app", "0.162.1")])
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "async": "50"})
    assert _toml(config)["features"] == {"async_compaction": True}
    # every Codex new enough again: the table comes back in place of the bare key
    monkeypatch.setattr(codex_agent, "codex_readers", lambda: [codex_agent.CodexReader("cli", "0.163.0")])
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "async": "50"})
    assert _toml(config)["features"]["async_compaction"] == {"enabled": True, "model_async_compact_threshold_percent": 50}


def test_async_blocked_versions() -> None:
    R = codex_agent.CodexReader
    assert codex_agent.async_blocked([]) == [R("cli")]
    assert codex_agent.async_blocked([R("cli", "0.163.0-alpha.8"), R("app", "0.163.0-alpha.10.2"), R("cli", "0.164.0")]) == []
    assert codex_agent.async_blocked([R("cli", "0.163.0-alpha.5")]) == [R("cli", "0.163.0-alpha.5")]
    assert codex_agent.async_blocked([R("ide", "")]) == [R("ide", "")]
    assert codex_agent.async_blocked([R("cli", "0.162.1")])


def test_extension_readers(tmp_path) -> None:
    root = tmp_path / ".vscode" / "extensions"
    copy = root / "openai.chatgpt-26.51111-darwin-arm64" / "bin" / "macos-aarch64"
    copy.mkdir(parents=True)
    (copy / "codex-package.json").write_text('{"name": "codex", "version": "0.169.0-alpha.11.1"}')
    (root / "openai.chatgpt-1.0.0").mkdir()
    (root / ".obsolete").write_text('{"openai.chatgpt-1.0.0": true}')
    (root / "other.ext-1.0").mkdir()
    assert codex_agent._extension_readers(tmp_path) == [codex_agent.CodexReader("ide", "0.169.0-alpha.11.1")]


# Keys that hold Codex's compaction (codex_compact_held_test.go)

def test_compact_held_none(homes) -> None:
    assert codex_agent.compact_held() == []
    (homes / "codex" / "config.toml").write_text('model = "x"\n')
    assert codex_agent.compact_held() == []


# The Codex app's error page (codex_app_crash_test.go)

def _log(root, day, text, mod):
    folder = root / day.strftime("%Y") / day.strftime("%m") / day.strftime("%d")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "codex-desktop-581d5b6a-0.log"
    path.write_text(text)
    os.utime(path, (mod, mod))
    return path


def _line(at, what):
    stamp = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    if what == "fatal":
        return f"{stamp} error [AppServerConnection] fatal_error_broadcasted initialized=true listenerCount=2\n"
    return f"{stamp} error [AppServerConnection] Codex CLI process exited classifiedAsExpected=true code=0\n"


def test_app_crashed_reads_its_own_logs(tmp_path, monkeypatch) -> None:
    from openprogram.models.gateway.codex import app as codex_app
    root = tmp_path / "Logs" / "com.openai.codex"
    monkeypatch.setattr(codex_app, "log_roots", lambda: [root])
    since = datetime(2026, 11, 5, 23, 59, 58, tzinfo=timezone.utc).timestamp()
    assert codex_app.app_crashed(since) == (None, True)  # the app never ran
    day = datetime.fromtimestamp(since - 7200, timezone.utc)
    path = _log(root, day, _line(since - 3600, "fatal") + _line(since + 1, "exit"), since + 1)
    assert codex_app.app_crashed(since)[0] is None  # the clean exit and an old page
    half = _line(since + 3, "fatal")
    path.write_text(_line(since + 1, "exit") + half[:-1])
    os.utime(path, (since + 3, since + 3))
    assert codex_app.app_crashed(since)[0] is None  # a line still being written
    path.write_text(_line(since + 1, "exit") + half)
    os.utime(path, (since + 3, since + 3))
    assert codex_app.app_crashed(since) == (since + 3, True)
    os.utime(path, (since - 60, since - 60))
    assert codex_app.app_crashed(since)[0] is None  # a file untouched since the end
    nxt = datetime.fromtimestamp(since + 3600, timezone.utc)
    _log(root, nxt, _line(since + 1, "exit") + _line(since + 4, "fatal"), since + 5)
    assert codex_app.app_crashed(since)[0] == since + 4


@pytest.fixture
def watch(monkeypatch):
    from openprogram.models.gateway.codex import app as codex_app
    monkeypatch.setattr(codex_app, "_watch", codex_app._Watch())
    monkeypatch.setattr(codex_app, "app_open", lambda: (True, True))
    monkeypatch.setattr(codex_app, "app_servers", lambda home: [7])
    return codex_app


def test_page_reopens_the_app_only_with_the_setting(tmp_path, watch, monkeypatch) -> None:
    """codexAppCrashStep: the page reopens the app with Restart the Codex app
    on; off, the row says to; a request or a turn since leaves it."""
    codex_app = watch
    since = time.time()
    monkeypatch.setattr(codex_app, "app_crashed", lambda s: (since + 2, True))
    reopened = []
    monkeypatch.setattr(codex_app, "relaunch_app", lambda: reopened.append(1) or "")
    idle = lambda: (0, since - 100)  # noqa: E731
    monkeypatch.setattr(codex_app, "relaunch_on", lambda: True)
    codex_app._watch_crash(since)
    codex_app.crash_step(tmp_path, since + 3, idle)
    assert reopened == [1] and codex_app.problem() == ""
    # off: the app is left, the row says to reopen it
    monkeypatch.setattr(codex_app, "relaunch_on", lambda: False)
    codex_app._watch_crash(since)
    codex_app.crash_step(tmp_path, since + 3, idle)
    assert reopened == [1] and "quit it and open it again" in codex_app.problem()
    # forgotten once the app-server running then is gone
    monkeypatch.setattr(codex_app, "app_servers", lambda home: [8])
    codex_app.crash_step(tmp_path, since + 4, idle)
    assert codex_app.problem() == ""
    # a request after the page: Codex goes on, nothing done
    monkeypatch.setattr(codex_app, "relaunch_on", lambda: True)
    codex_app._watch_crash(since)
    codex_app.crash_step(tmp_path, since + 3, lambda: (0, since + 5))
    assert reopened == [1] and codex_app.problem() == ""
    # a turn begun after the page
    rollout = tmp_path / "sessions" / "2026" / "rollout.jsonl"
    rollout.parent.mkdir(parents=True)
    stamp = datetime.fromtimestamp(since + 4, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    rollout.write_text(f'{{"timestamp":"{stamp}","type":"event_msg","payload":{{"type":"task_started"}}}}\n')
    codex_app._watch_crash(since)
    codex_app.crash_step(tmp_path, since + 5, idle)
    assert reopened == [1]
    # no page within the minute: the watch ends
    monkeypatch.setattr(codex_app, "app_crashed", lambda s: (None, True))
    codex_app._watch_crash(since)
    codex_app.crash_step(tmp_path, since + codex_app.CRASH_WAIT + 1, idle)
    assert codex_app._watch.crash_by == 0


# No gateway key in an agent's files

def test_codex_files_hold_a_key_naming_codex(homes) -> None:
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.keys import agent_of_key, gateway_key
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    table = _toml(homes / "codex" / "config.toml")["model_providers"]["openprogram"]
    assert agent_of_key(table["experimental_bearer_token"]) == "codex"
    engine.disconnect("codex")
    engine.connect("codex", {"model": "deepseek/deepseek-chat", "scope": "profile"})
    for path in (homes / "codex").rglob("*"):
        if path.is_file():
            assert gateway_key() not in path.read_text(errors="ignore"), path


def test_codex_connected_with_the_gateway_key_gets_its_own_on_the_next_sync(homes, monkeypatch) -> None:
    """A connection made while agents were given the gateway key is written
    again with the agent's own on its next sync, nothing asked of the user."""
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.keys import agent_of_key, gateway_key
    real = engine.agent_key
    monkeypatch.setattr(engine, "agent_key", lambda agent: gateway_key())
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    monkeypatch.setattr(engine, "agent_key", real)
    config = homes / "codex" / "config.toml"
    assert _toml(config)["model_providers"]["openprogram"]["experimental_bearer_token"] == gateway_key()
    assert engine.owned("codex") and engine.sync("codex")
    assert agent_of_key(_toml(config)["model_providers"]["openprogram"]["experimental_bearer_token"]) == "codex"
    assert engine.owned("codex") and not engine.sync("codex")


def _shell_profile(folder: Path, name: str) -> shellfn.Profile:
    """The profile of the shell a terminal opens here: a POSIX shell's ``name``, on Windows PowerShell's."""
    if sys.platform == "win32":
        return shellfn.Profile("powershell", folder / "profile.ps1", True)
    return shellfn.Profile("posix", folder / name, True)


def _in_terminal(profile: shellfn.Profile, args, **options) -> subprocess.CompletedProcess:
    """``codex`` with ``args``, typed in a shell that has read ``profile``."""
    if sys.platform == "win32":
        typed = profile.path.with_name("typed.ps1")
        typed.write_text(". $args[0]\n$typed = @($args | Select-Object -Skip 1)\ncodex @typed\nexit $LASTEXITCODE\n")
        shell = ["powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(typed)]
    else:
        shell = ["/bin/sh", "-c", '. "$1"; shift; codex "$@"', "shell"]
    return subprocess.run([*shell, str(profile.path), *args], text=True, capture_output=True, **options)


def test_terminal_launcher_loads_without_site_packages():
    from openprogram.models.gateway.agents import codex_cli_launch

    subprocess.run(
        [sys.executable, "-I", "-S", "-c", "import runpy, sys; runpy.run_path(sys.argv[1])",
         codex_cli_launch.__file__],
        check=True, timeout=15,
    )


def test_terminal_launcher_reports_incomplete_configuration_in_the_readers_language(tmp_path):
    from openprogram.host._platform.language import speaking
    from openprogram.models.gateway.agents.codex_cli_launch import _launch_defaults

    private = tmp_path / "openprogram-cli"
    private.mkdir()
    (private / ".cli-connected").touch()
    for language, message in (("zh", "网关配置不完整"), ("en", "gateway configuration is incomplete")):
        with speaking(language), pytest.raises(ValueError, match=message):
            _launch_defaults("codex", tmp_path, [], {})


def test_desktop_and_terminal_route_independently(homes, monkeypatch):
    from openprogram.models.gateway import keys
    from openprogram.models.gateway.agents import codex_cli, engine

    monkeypatch.setenv("HOME", str(homes))
    monkeypatch.setenv("USERPROFILE", str(homes))
    monkeypatch.setattr(codex_cli, "installed", lambda: True)
    profile = _shell_profile(homes, ".bashrc")
    monkeypatch.setattr(shellfn, "shell_profiles", lambda: [profile])
    native = codex_agent.config_path()
    native.write_text('model = "official"\n')
    (native.parent / "auth.json").write_text('{"test":"private"}')
    (native.parent / "custom.config.toml").write_text('model = "custom"\n')
    binary = command_file(homes / "bin", "codex")
    if sys.platform == "win32":
        said = homes / "bin" / "said.py"
        said.write_text("import os, sys\nprint(os.environ['CODEX_HOME'], *sys.argv[1:], sep='\\n')\n")
        binary.write_text(f'@"{sys.executable}" -I "{said}" %*\n')
    else:
        binary.write_text('#!/bin/sh\nprintf "%s\\n" "$CODEX_HOME" "$@"\n')
    monkeypatch.setenv("PATH", str(binary.parent) + os.pathsep + os.environ["PATH"])

    def terminal(*args):
        done = _in_terminal(profile, args)
        assert done.returncode == 0, done.stderr
        return done.stdout.splitlines()

    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    cli = codex_cli.config_path()
    (native.parent / "models_cache.json").write_text('{"models":[{"slug":"own","visibility":"list"}]}')
    args = terminal("exec", "one argument")
    assert args[0] == str(native.parent) and args[-2:] == ["exec", "one argument"]
    assert 'model_provider="openai"' in args
    assert terminal("login", "status") == [str(native.parent), "login", "status"]
    assert terminal("app", ".") == [str(native.parent), "app", "."]
    assert _toml(cli) == {"model": "official"}
    assert _toml(native.parent / "custom.config.toml")["model"] == "custom"
    assert not (cli.parent / "custom.config.toml").exists()
    assert not (cli.parent / "auth.json").exists()
    assert _toml(native)["model_provider"] == "openprogram"
    engine.connect("codex_cli", {"model": "openrouter/x"})
    app_doc, cli_doc = _toml(native), _toml(cli)
    assert (app_doc["model"], cli_doc["model"]) == ("deepseek/deepseek-chat", "openrouter/x")
    for name, doc, path in (("codex", app_doc, native), ("codex_cli", cli_doc, cli)):
        assert doc["model_catalog_json"] == str(path.parent / "openprogram-models.json")
        assert keys.agent_of_key(doc["model_providers"]["openprogram"]["experimental_bearer_token"]) == name
    engine.disconnect("codex")
    assert _toml(native)["model"] == "official" and _toml(cli)["model"] == "openrouter/x"
    engine.disconnect("codex_cli")
    assert not profile.path.exists() or "# >>> openprogram codex >>>" not in profile.path.read_text()
    assert _toml(cli) == {"model": "official"}
    assert (native.parent / "auth.json").read_text() == '{"test":"private"}'
    native.write_text('model = "a-new-native-default"\n')
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    assert 'model="a-new-native-default"' in terminal("exec", "message")


def test_native_login_and_resume_across_routing(homes, monkeypatch):
    """Use the real CLI, synthetic credentials, and a Responses endpoint on loopback."""
    import json
    import shutil
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from openprogram.models.gateway import address
    from openprogram.models.gateway.agents import codex_cli, engine

    if not shutil.which("codex"):
        pytest.skip("requires an installed Codex CLI")

    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost,::1")
    requests = []

    class Stub(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, request["model"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for state in ("created", "completed"):
                event = {"type": f"response.{state}",
                         "response": {"id": "resp_test", "object": "response", "output": [],
                                      "status": "completed" if state == "completed" else "in_progress"}}
                self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: base)
    monkeypatch.setattr(codex_cli, "installed", lambda: True)
    # -I takes the installed package, which in a worktree is that of another checkout.
    python, isolated, launcher, *rest = codex_cli._program()
    here = homes / "launch.py"
    here.write_text(f"import runpy, sys\nsys.path[:0] = {[str(Path(codex_cli.__file__).parents[4])]!r}\n"
                    f"runpy.run_path({launcher!r}, run_name='__main__')\n", encoding="utf-8")
    monkeypatch.setattr(codex_cli, "_program", lambda: [python, isolated, str(here), *rest])
    monkeypatch.setenv("HOME", str(homes))
    monkeypatch.setenv("USERPROFILE", str(homes))
    profile = _shell_profile(homes, ".profile")
    profile.path.touch()
    monkeypatch.setattr(shellfn, "shell_profiles", lambda: [profile])
    source = codex_agent.config_path()
    source.write_text('model="gpt-5.4"\nmodel_provider="local_test"\n'
                      f'[model_providers.local_test]\nname="fixture"\nbase_url="{base}/native"\nwire_api="responses"\n')

    def run(*args, input=None, check=True):
        if sys.platform == "win32" and not profile.path.exists():
            profile.path.touch()  # one that held nothing but the function goes with it
        done = _in_terminal(profile, args, input=input, cwd=homes, timeout=60)
        assert not check or done.returncode == 0, done.stderr
        return done

    def thread(*args):
        output = run("exec", "--json", "--skip-git-repo-check", *args).stdout
        return next(event["thread_id"] for event in map(json.loads, output.splitlines())
                    if event.get("type") == "thread.started")

    try:
        run("login", "--with-api-key", input="sk-synthetic-regression")
        old = thread("say hi")
        engine.connect("codex", {"model": "deepseek/deepseek-chat"})
        assert run("login", "status").returncode == 0
        assert thread("resume", old, "continue") == old
        assert requests[-1] == ("/native/responses", "gpt-5.4")
        run("logout")
        assert run("login", "status", check=False).returncode != 0
        run("login", "--with-api-key", input="sk-replacement-regression")
        engine.connect("codex_cli", {"model": "openrouter/x"})
        new = thread("--model", "one-session-choice", "say hi")
        assert requests[-1] == ("/gateway/openai/v1/responses", "one-session-choice")
        engine.disconnect("codex_cli")
        engine.disconnect("codex")
        assert thread("resume", new, "continue") == new
        assert requests[-1][0] == "/native/responses"
        assert run("login", "status").returncode == 0
        assert not (codex_cli.home() / "auth.json").exists()
        assert not (codex_cli.home() / "sessions").exists()
    finally:
        server.shutdown()
        server.server_close()

@pytest.mark.parametrize("args", [
    ["-p", "work"], ["--profile", "work"], ["--profile=work"], ["-pwork"], ["-p=work"],
])
def test_explicit_cli_profile_overrides_managed_model_defaults(tmp_path, args):
    from openprogram.models.gateway.agents.codex_cli_launch import _explicit_profile

    (tmp_path / "work.config.toml").write_text('model="chosen"\nmodel_provider="my-provider"\n')
    assert _explicit_profile(tmp_path, ["exec", *args]) == {"model": "chosen", "model_provider": "my-provider"}
    assert _explicit_profile(tmp_path, ["exec", "--", *args]) == {}
