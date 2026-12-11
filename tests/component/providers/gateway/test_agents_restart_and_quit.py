"""An app's restart after a connect or a disconnect, on macOS and Windows; the
advice shown after a disconnect; putting agents back as OpenProgram quits
(magpie ``apprestart_test.go``, ``quitrestore_test.go``, ``runninglately``)."""
from __future__ import annotations

import json
import os
import sys
import time

import pytest

from openprogram.models.gateway.agents import running
from openprogram.models.gateway.agents.base import Agent, App, Write
from openprogram.models.gateway.agents.running import WinProc


@pytest.fixture
def registry(agent_home, monkeypatch):
    """A registry of two file agents: ``workbuddy`` (an app restarted after a
    change) and ``plain``."""
    from openprogram.models.gateway import agents

    def file_agent(agent_id: str, **more) -> Agent:
        path = agent_home / f".{agent_id}" / "settings.json"
        return Agent(id=agent_id, name=agent_id.title(), icon="", kind="app", path=lambda: path,
                     dir=lambda: path.parent,
                     wire=lambda at: [Write(path, "json", sets={"baseUrl": at.base("openai-chat"), "model": at.model})],
                     **more)
    made = [file_agent("workbuddy", notice=lambda: "restart WorkBuddy to use this",
                       notice_off=lambda: "restart WorkBuddy to go back to its own models",
                       app=App("com.tencent.workbuddy.mac", ("WorkBuddy.app",))),
            file_agent("plain")]
    monkeypatch.setattr(agents, "all_agents", lambda: list(made))
    return agent_home


# The advice and the restart after a disconnect

def test_disconnect_says_its_advice_until_the_next_change(registry, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine, marks
    monkeypatch.setattr(running, "_find", lambda agent, fresh=False: None)
    row = engine.connect("workbuddy", {"model": "deepseek/deepseek-chat"})
    assert row["notice"] == "restart WorkBuddy to use this"
    row = engine.disconnect("workbuddy")
    assert row["notice"] == "restart WorkBuddy to go back to its own models"
    # kept across a reload: it is in the state folder
    assert marks.disconnected_at("workbuddy") is not None
    assert engine.status("workbuddy")["notice"] == "restart WorkBuddy to go back to its own models"
    # an agent with no off-state advice says nothing
    engine.connect("plain", {"model": "deepseek/deepseek-chat"})
    assert engine.disconnect("plain")["notice"] == ""
    # the next connect takes it away
    engine.connect("workbuddy", {"model": "deepseek/deepseek-chat"})
    assert marks.disconnected_at("workbuddy") is None
    assert engine.status("workbuddy")["notice"] == "restart WorkBuddy to use this"


def test_restart_offered_after_a_disconnect(registry, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine
    started = time.time() - 3600
    monkeypatch.setattr(running, "_find", lambda agent, fresh=False: running.AppRun(None, None, started))
    assert engine.connect("workbuddy", {"model": "deepseek/deepseek-chat"})["restart"]
    row = engine.disconnect("workbuddy")
    assert row["restart"] and not row["config"]["applied"]
    assert engine.changed_at("workbuddy") and engine.changed_at("workbuddy") > started
    # an app started since is on what it reads now
    monkeypatch.setattr(running, "_find", lambda agent, fresh=False: running.AppRun(None, None, time.time() + 5))
    assert not engine.status("workbuddy")["restart"]
    # the plain agent's app is no restartable one
    assert running.app_behind(Agent(id="plain", name="P", icon="", path=lambda: registry, wire=lambda at: []),
                              time.time()) is None


def test_restart_apps_are_magpies() -> None:
    assert set(running.RESTART_APPS) == {"claude_desktop", "workbuddy", "workbuddy-ai", "openmausbot", "pi_desktop",
                                         "antigravity", "codex-app", "codex"}
    cases = [
        ("claude_desktop", r"C:\Users\u\AppData\Local\AnthropicClaude\app-2.9939.2\claude.exe", True),
        ("claude_desktop", r"C:\Users\u\AppData\Local\AnthropicClaude\claude.exe", True),
        ("claude_desktop", r"C:\Program Files\WindowsApps\Claude_1.0.0.0_x64__pzs8sxrjxfjjc\app\claude.exe", True),
        ("claude_desktop", r"C:\Program Files\WindowsApps\AnthropicPBC.Claude_1.0.0.0_x64__fnn82j28hfe8t\app\Claude.exe", True),
        ("claude_desktop", r"C:\Users\u\.local\bin\claude.exe", False),
        ("claude_desktop", r"C:\Users\u\AppData\Local\AnthropicClaude\Update.exe", False),
        ("workbuddy", r"C:\Program Files\WorkBuddy\WorkBuddy.exe", True),
        ("workbuddy", r"C:\Program Files\WorkBuddy AI\WorkBuddy.exe", False),
        ("workbuddy", r"C:\Program Files\WorkBuddy\resources\cli\codebuddy.exe", False),
        ("openmausbot", r"C:\Users\u\AppData\Local\Programs\openmausbot\OpenMausBot.exe", True),
        ("antigravity", r"C:\Users\u\AppData\Local\Programs\antigravity\Antigravity.exe", True),
    ]
    for agent_id, image, want in cases:
        assert running.RESTART_APPS[agent_id].win(image) is want, (agent_id, image)
    assert running.RESTART_APPS["workbuddy-ai"].win is None


def test_runs_script() -> None:
    win = r"C:\Program Files\WorkBuddy\WorkBuddy.exe"
    mac = "/Applications/WorkBuddy AI.app/Contents/MacOS/Electron"
    cases = [
        (f'"{win}"', win, False),
        (f'"{win}" --type=gpu-process --no-sandbox --user-data-dir="C:\\Users\\y\\.workbuddy\\app" /prefetch:2', win, False),
        (f'"{win}" --type=crashpad-handler --user-data-dir=C:\\Users\\y\\.workbuddy\\app /prefetch:4 --no-rate-limit', win, False),
        (f'"{win}" "workbuddy://open?task=1"', win, False),
        (f'"{win}" --disable-warning=ExperimentalWarning "C:\\Program Files\\WorkBuddy\\resources\\app.asar\\main\\daemon-app-server-entry.js" --stdio', win, True),
        (f'"{win}" "C:\\Program Files\\WorkBuddy\\resources\\app.asar.unpacked\\cli\\bin\\codebuddy" --prewarm', win, True),
        (f'"{win}" "C:\\Program Files\\WorkBuddy\\resources\\app.asar.unpacked\\cli\\bin\\codebuddy" --prewarm', "", True),
        (mac, mac, False),
        (mac + " -psn_0_123456", mac, False),
        (mac + " /Applications/WorkBuddy AI.app/Contents/Resources/app.asar/main/sidecar-entry.js --token t", mac, True),
        (mac + " /Applications/WorkBuddy AI.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy --serve", mac, True),
        ("/Applications/WorkBuddy AI.app/Contents/Frameworks/WorkBuddy Helper (Renderer).app/Contents/MacOS/"
         "WorkBuddy Helper (Renderer) --type=renderer --user-data-dir=/Users/u/Library/Application Support/WorkBuddy", mac, False),
        ("/Applications/X.app/Contents/MacOS/X /tmp/server.MJS", "", True),
        ("", "", False),
    ]
    for cmd, exe, want in cases:
        assert running.runs_script(cmd, exe) is want, cmd


def test_mac_app_running_leaves_its_sidecar_out(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    bundle = tmp_path / "WorkBuddy.app"
    exe = bundle / "Contents" / "MacOS" / "Electron"
    monkeypatch.setattr(running, "app_bundles", lambda app: [bundle])
    monkeypatch.setattr(running, "_executable", lambda b: exe)
    sidecar = (7200.0, f"{exe} {bundle}/Contents/Resources/app.asar/main/sidecar-entry.js --token t")
    monkeypatch.setattr(running, "list_running", lambda pattern: [sidecar, (60.0, str(exe))])
    run = running.find_app(App("com.tencent.workbuddy.mac", ("WorkBuddy.app",)), fresh=True)
    assert run is not None and time.time() - run.since == pytest.approx(60, abs=2)
    monkeypatch.setattr(running, "list_running", lambda pattern: [sidecar])
    assert running.find_app(App("com.tencent.workbuddy.mac", ("WorkBuddy.app",)), fresh=True) is None


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(running, "CLOSE_WAIT", 3.0)
    monkeypatch.setattr(running, "BACK_WAIT", 1.0)
    monkeypatch.setattr(running, "TRAY_GRACE", 0.1)
    monkeypatch.setattr(running, "WIN_POLL", 0.02)


def _workbuddy() -> Agent:
    return Agent(id="workbuddy", name="WorkBuddy", icon="", path=lambda: None, wire=lambda at: [])


@pytest.mark.parametrize("case", ["tray", "asking", "quits itself"])
def test_windows_restart_ends_an_app_in_the_tray(windows, monkeypatch, case) -> None:
    exe = r"C:\Program Files\WorkBuddy\WorkBuddy.exe"
    state = {"alive": True, "start": time.time() - 3600, "closed": 0.0}

    def procs(name):
        if state["closed"] and case == "quits itself" and time.monotonic() - state["closed"] >= 0.06:
            state["alive"] = False
        if not state["alive"] or name.lower() != "workbuddy.exe":
            return []
        return [WinProc(11, 10, exe, f'"{exe}" --type=renderer', state["start"] + 1),
                WinProc(10, 4, exe, f'"{exe}"', state["start"]),
                WinProc(13, 10, exe, f'"{exe}" "C:\\x\\app.asar\\main\\sidecar-entry.js"', state["start"] - 7200),
                WinProc(20, 4, r"C:\Program Files\WorkBuddy AI\WorkBuddy.exe", "", state["start"] - 3600)]
    did: list[str] = []

    def close(pids):
        did.append("close " + " ".join(map(str, sorted(pids))))
        state["closed"] = time.monotonic()

    def shown(pids):
        if case == "asking":
            return True
        return time.monotonic() - state["closed"] < 0.03

    def end(pid):
        did.append(f"end {pid}")
        state["alive"] = False

    def launch(main):
        did.append(f"open {main.image}")
        state.update(alive=True, start=time.time(), closed=0.0)
    monkeypatch.setattr(running, "win_procs", procs)
    monkeypatch.setattr(running, "win_close", close)
    monkeypatch.setattr(running, "win_shown", shown)
    monkeypatch.setattr(running, "win_end", end)
    monkeypatch.setattr(running, "win_launch", launch)
    agent = _workbuddy()
    behind = running.app_behind(agent, time.time())
    assert behind is not None and behind.since == state["start"] and behind.main.pid == 10
    began = time.monotonic()
    assert running.restart_app(agent, time.time()) == ""
    took = time.monotonic() - began
    want = {"tray": ["close 10 11", "end 10", "open " + exe],
            "asking": ["close 10 11", "end 10", "open " + exe],
            "quits itself": ["close 10 11", "open " + exe]}[case]
    assert did == want
    if case == "asking":
        assert took >= 3.0
    else:
        assert took < 2.0
    assert running.app_behind(agent, time.time() - 5) is None


def test_windows_running_says_yes_and_relaunch_targets(windows, tmp_path) -> None:
    assert running.any_running(r"(^|/)codex( |$)") and not running.any_running()
    assert running.launch_target(WinProc(1, 0, r"C:\x\claude.exe", aumid="Claude_pzs8sxrjxfjjc!Claude")) == (
        "explorer.exe", "shell:AppsFolder\\Claude_pzs8sxrjxfjjc!Claude")
    squirrel = tmp_path / "AnthropicClaude"
    (squirrel / "app-2.9939.2").mkdir(parents=True)
    (squirrel / "claude.exe").write_text("")
    image = str(squirrel / "app-2.9939.2" / "claude.exe")
    assert running.launch_target(WinProc(1, 0, image)) == (str(squirrel / "claude.exe"), "")
    assert running.launch_target(WinProc(1, 0, r"C:\P\OpenMausBot.exe")) == (r"C:\P\OpenMausBot.exe", "")


@pytest.mark.skipif(sys.platform != "darwin", reason="the kernel's process start is read on macOS")
def test_mac_process_start_from_the_kernel() -> None:
    import subprocess
    started = running._started(os.getpid())
    assert started is not None and 0 <= time.time() - started < 3600 * 24
    assert running._started(999999) is None
    child = subprocess.Popen(["sleep", "5"])
    try:
        found = running._list_now(r"^sleep 5$")
        assert any(cmd == "sleep 5" and 0 <= up < 5 for up, cmd in found)
    finally:
        child.kill()


# Putting agents back on quit

def test_restore_on_quit_and_connect_again_at_start(registry, monkeypatch) -> None:
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import engine, lifecycle, marks
    monkeypatch.setattr(running, "_find", lambda agent, fresh=False: None)
    path = registry / ".plain" / "settings.json"
    path.parent.mkdir()
    path.write_text('{"model": "mine"}')
    engine.connect("plain", {"model": "deepseek/deepseek-chat"})
    engine.connect("workbuddy", {"model": "openai/gpt-5"})
    engine.disconnect("workbuddy")  # the user's own: stays off

    assert lifecycle.restore_on_quit() == []  # off by default
    assert stash.entry("plain") is not None
    marks.set_restore_on_quit(True)
    assert lifecycle.restore_on_quit() == ["plain"]
    assert json.loads(path.read_text()) == {"model": "mine"}
    assert stash.entry("plain") is None and marks.disconnected_at("plain") is None

    assert lifecycle.rewire_after_quit() == ["Plain"]
    assert json.loads(path.read_text())["model"] == "deepseek/deepseek-chat"
    assert stash.entry("workbuddy") is None
    # the record goes: a second start connects nothing again
    engine.disconnect("plain")
    assert lifecycle.rewire_after_quit() == []


def test_one_connected_or_turned_off_meanwhile_is_left(registry, monkeypatch) -> None:
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import engine, lifecycle, marks
    monkeypatch.setattr(running, "_find", lambda agent, fresh=False: None)
    marks.set_restore_on_quit(True)
    engine.connect("plain", {"model": "deepseek/deepseek-chat"})
    engine.connect("workbuddy", {"model": "openai/gpt-5"})
    assert sorted(lifecycle.restore_on_quit()) == ["plain", "workbuddy"]
    engine.connect("plain", {"model": "openai/gpt-5"})  # by hand while it was closed
    engine.connect("workbuddy", {"model": "openai/gpt-5"})
    engine.disconnect("workbuddy")  # and off again by the user
    assert lifecycle.rewire_after_quit() == []
    assert stash.entry("plain")["values"]["model"] == "openai/gpt-5" and stash.entry("workbuddy") is None


# Stash rows named <id>#<name>

def test_profile_rows_count_as_agents_and_side_records_dont(agent_home) -> None:
    from openprogram.models.gateway import stash
    stash.put("omp#work", {"files": {}, "values": {"model": "x"}})
    stash.put("hermes#coder", {"values": {"model": "y"}})
    stash.put("dsh#search", {"pinned": ["a"]})
    stash.put("hermes#off", {"/home/u/.hermes/config.yaml": {"magpie": "x"}})
    stash.put("qwenpaw#writer", {"files": {"/home/u/.qwenpaw/agents/writer.json": {}}, "values": {"model": "z"}})
    stash.put("workbuddy#outputs", {"wanted": {"/home/u/.workbuddy/models.json": {"m": [1]}}})
    stash.put("plain", {"files": {}, "values": {}})
    stash.keep_take_out("alma", {"id": 1})
    rows = ["hermes#coder", "omp#work", "plain", "qwenpaw#writer"]
    assert sorted(stash.agents()) == rows
    assert sorted(stash.connected()) == rows


# A pick of the agent's own model; Claude Desktop's isolated copy

def test_a_pick_of_its_own_model_is_left_to_the_agent(registry, monkeypatch) -> None:
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import engine
    path = registry / ".own" / "settings.json"
    picked: list[str] = []

    def pick(value: str) -> bool:
        if value != "own-model":
            return False
        picked.append(value)
        return True
    own = Agent(id="own", name="Own", icon="", kind="app", path=lambda: path, dir=lambda: path.parent,
                wire=lambda at: [Write(path, "json", sets={"model": at.model})], pick_own=pick)
    monkeypatch.setattr(agents, "all_agents", lambda: [own])
    row = engine.connect("own", {"model": "own-model"})
    assert picked == ["own-model"] and not row["config"]["applied"] and not path.exists()
    # one of OpenProgram's models is wired as usual
    assert engine.connect("own", {"model": "deepseek/deepseek-chat"})["config"]["applied"]
    assert picked == ["own-model"]


def test_desktop_copy_names_its_rows(registry, monkeypatch) -> None:
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import claude_desktop, engine
    rows = {"claude_desktop": Agent(id="claude_desktop", name="Claude Desktop", icon="", kind="app",
                                    path=lambda: registry / "d.json", wire=lambda at: []),
            "claude_code#twin": Agent(id="claude_code#twin", name="Claude Code · Twin", icon="",
                                      path=lambda: registry / "c.json", wire=lambda at: [])}
    monkeypatch.setattr(agents, "all_agents", lambda: list(rows.values()))
    monkeypatch.setattr(claude_desktop, "twin_code", lambda agent_id: agent_id == "claude_code#twin")
    monkeypatch.setattr(claude_desktop, "isolated_on", lambda values=None: (values or {}).get("runs_in") == "isolated")
    twin = engine.status("claude_code#twin")
    assert twin["twinCode"] and twin["through"] == f"On OpenProgram through {claude_desktop.LAUNCHER_NAME}"
    assert engine.status("claude_desktop")["label"] == "Claude Desktop"
    from openprogram.models.gateway import stash
    monkeypatch.setattr(stash, "entry", lambda agent_id: {"values": {"runs_in": "isolated"}}
                        if agent_id == "claude_desktop" else None)
    monkeypatch.setattr(engine, "drift", lambda agent, record: ([], None))
    assert engine.status("claude_desktop")["label"] == claude_desktop.LAUNCHER_NAME


# What an agent says of itself: on by hand, through an app, its picks read back

def test_wired_through_and_read_back(registry, monkeypatch) -> None:
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.agents.base import Field, Live
    taken: list[dict] = []
    by_hand = {"on": True}
    hand = Agent(id="hand", name="Hand", icon="", kind="app", path=lambda: registry / "h", wire=lambda at: [],
                 fields=[Field("model", "Model", options=lambda: [("ours", "OpenProgram", "a model source there")])],
                 live=Live(connect=lambda at, kept: {}, disconnect=lambda kept: (taken.append(kept), by_hand.update(on=False))),
                 wired=lambda: by_hand["on"], read_back=lambda: {"model": "its-own"})
    through = Agent(id="through", name="Through", icon="", path=lambda: registry / "t", wire=lambda at: [],
                    through_app=lambda: "On OpenProgram through the App app")
    monkeypatch.setattr(agents, "all_agents", lambda: [hand, through])
    row = engine.status("hand")
    assert row["config"]["applied"] and row["values"]["model"] == "its-own"
    assert row["fields"][0]["options"] == [{"value": "ours", "label": "OpenProgram", "note": "a model source there"}]
    row = engine.disconnect("hand")
    assert taken == [{}] and not row["config"]["applied"]
    row = engine.status("through")
    assert row["through"] == "On OpenProgram through the App app" and not row["config"]["applied"]


def test_after_quit_runs_before_the_app_opens_again(registry, monkeypatch) -> None:
    from openprogram.models.gateway.codex import app as codex_app
    said: list[str] = []
    monkeypatch.setattr(codex_app, "app_quit_done", lambda agent_id: said.append(f"codex_app {agent_id}"))
    agent = Agent(id="codex", name="Codex", icon="", path=lambda: registry, wire=lambda at: [],
                  after_quit=lambda: said.append("own"))
    running._quit_done(agent)
    assert said == ["own", "codex_app codex"]
    # one that fails is logged; the rest still run
    agent.after_quit = lambda: 1 / 0
    running._quit_done(agent)
    assert said[-1] == "codex_app codex"


def test_reseat_leaves_an_agents_own_picks() -> None:
    from openprogram.models.gateway.agents.lifecycle import _own_pick
    assert _own_pick("openrouter:anthropic/claude") and _own_pick("default")
    assert not _own_pick("deepseek/deepseek-chat") and not _own_pick("openrouter/anthropic/claude:free")


def test_provider_choice_says_what_it_does_before_connecting(registry) -> None:
    from openprogram.models.gateway.agents import avibe, claude_science
    from openprogram.models.gateway.agents.engine import _field_row
    for module in (avibe, claude_science):
        [row] = [_field_row(f) for f in module.agent().fields if f.key == "provider"]
        assert row["options"] == [{"value": "openprogram", "label": "OpenProgram", "note": module.PROVIDER_NOTE}]


def test_a_stopped_distros_miniq_row_is_shown_and_never_written(registry, monkeypatch) -> None:
    from openprogram.models.gateway.agents import miniq
    from openprogram.models.gateway.agents.engine import AgentConfigError
    stopped = miniq.agent_in("Ubuntu", registry / "wsl-home", live=False)
    assert stopped.id == "miniq@wsl:Ubuntu"
    with pytest.raises(AgentConfigError, match="isn't running"):
        stopped.wire(None)
    stopped.live.disconnect({"was": {"x": 1}})  # nothing is told while it is off
