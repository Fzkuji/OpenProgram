"""The Codex app on the gateway's models, after yetone/magpie's
``codexcat`` tests, ``codex_app_test.go``, ``codex_app_server_test.go``,
``codex_threads_test.go``, ``t3code_test.go``, ``codex_desktop_efforts_test.go``
and ``gone_test.go`` (MIT): the catalog's entries, the app-server's restart,
its threads, Windows' processes, Codex's sign-in, its detection."""
from __future__ import annotations

import json
import os
import sqlite3
import time
import tomllib
from pathlib import Path

import pytest

from openprogram.models.gateway.codex import app as codex_app
from openprogram.models.gateway.agents import codex as codex_agent
from openprogram.state.store.session.external_import import codex_threads


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    (tmp_path / "codex").mkdir()
    monkeypatch.setattr(codex_app, "_watch", codex_app._Watch())
    return tmp_path / "codex"


def _catalog(home, rows, chosen="", **kw):
    return {m["slug"]: m for m in json.loads(codex_app.catalog_text(chosen, [], rows, home=home, **kw))["models"]}


# The catalog (codexcat)

def test_instructions_by_longest_prefix(home, monkeypatch):
    monkeypatch.setattr(codex_app, "_fetch", lambda url: None)
    (home / "models_cache.json").write_text(json.dumps({"models": [
        {"slug": "gpt-5.5", "base_instructions": "five-five", "context_window": 400000},
        {"slug": "gpt-5.5-mini", "model_messages": {"instructions_template": "mini", "x": 1}},
        {"slug": "a/ours", "description": "Ours via OpenProgram", "base_instructions": "never"},
    ]}))
    from openprogram.models.gateway.codex.bundled import INSTRUCTIONS, PROMPT
    models = _catalog(home, [
        {"id": "openai/gpt-5.5-mini-2026", "context_window": 300000},
        {"id": "openai/gpt-5.5", "context_window": 1000000},
        {"id": "openai/gpt-6.2-sol-x", "context_window": 900000},
        {"id": "deepseek/deepseek-chat", "context_window": 128000},
        {"id": "x/ours", "context_window": 1000},
    ])
    mini = models["openai/gpt-5.5-mini-2026"]
    assert mini["base_instructions"] == "mini" and mini["model_messages"] == {"instructions_template": "mini", "x": 1}
    assert models["openai/gpt-5.5"]["base_instructions"] == "five-five"
    assert models["openai/gpt-6.2-sol-x"]["base_instructions"] == INSTRUCTIONS["gpt-6.2-sol"]
    assert models["deepseek/deepseek-chat"]["base_instructions"] == PROMPT  # offline: the bundled prompt
    assert models["x/ours"]["base_instructions"] == PROMPT
    # where Codex compacts: 272K, more for a model Codex holds to more, never above the window
    assert models["openai/gpt-5.5"]["auto_compact_token_limit"] == 400000
    assert models["openai/gpt-6.2-sol-x"]["auto_compact_token_limit"] == 500000
    assert "auto_compact_token_limit" not in models["openai/gpt-5.5-mini-2026"]  # held to gpt-5.5's 400K
    assert "auto_compact_token_limit" not in models["deepseek/deepseek-chat"]


def test_entries_carry_codexs_own_settings(home, monkeypatch):
    monkeypatch.setattr(codex_app, "base_instructions", lambda v: "P")
    (home / "config.toml").write_text('model_reasoning_effort = "xhigh"\n')
    models = _catalog(home, [
        {"id": "deepseek/deepseek-v4", "name": "DS", "context_window": 1000000, "vision": True,
         "thinking_levels": ["off", "high", "max"]},
        {"id": "openai/gpt-5.5", "name": "GPT", "context_window": 1000000, "vision": True,
         "thinking_levels": ["low", "medium", "high", "xhigh"], "fast": True},
        {"id": "z/text", "name": "Text", "context_window": None, "vision": False, "input": ["text"]},
    ])
    ds, gpt, text = models["deepseek/deepseek-v4"], models["openai/gpt-5.5"], models["z/text"]
    assert [lv["effort"] for lv in ds["supported_reasoning_levels"]] == ["none", "high", "max", "ultra"]
    assert ds["default_reasoning_level"] == "max"  # xhigh's nearest, a tie going up
    assert gpt["default_reasoning_level"] == "xhigh"
    assert "ultra" not in [lv["effort"] for lv in gpt["supported_reasoning_levels"]]
    assert ds["multi_agent_version"] == "v2" and ds["shell_type"] == "shell_command"
    assert ds["support_verbosity"] and ds["default_verbosity"] == "low" and ds["default_reasoning_summary"] == "none"
    assert ds["supports_image_detail_original"] is True
    assert gpt["service_tiers"] == [codex_app.FAST_TIER] and gpt["additional_speed_tiers"] == ["fast"]
    assert ds["service_tiers"] == [] and "additional_speed_tiers" not in ds
    for entry in models.values():
        assert entry["truncation_policy"] == {"mode": "tokens", "limit": 10000}
        assert entry["apply_patch_tool_type"] == "freeform"
        assert entry["description"].endswith(" via OpenProgram")
    assert "text only" in text["description"] and text["input_modalities"] == ["text"]
    assert text["context_window"] == 272000 and text["auto_compact_token_limit"] == 272000
    assert gpt["description"] == "GPT via OpenProgram"


def test_default_without_config_is_medium_or_high():
    assert codex_app.model_default(["low", "medium", "high"], "") == "medium"
    assert codex_app.model_default(["low", "high", "max"], "") == "high"
    assert codex_app.model_default(["max"], "") == "max"
    assert codex_app.model_default(["low", "high"], "", "low") == "low"
    assert codex_app.nearest_effort("none", ["low", "high"]) == "low"
    assert codex_app.nearest_effort("medium", ["low", "high"]) == "high"


def test_newest_release_first_and_the_users_keys_kept(home, monkeypatch):
    monkeypatch.setattr(codex_app, "base_instructions", lambda v: "P")
    rows = [{"id": "a/old", "provider": "a", "release_date": "2025-01-01"},
            {"id": "b/one", "provider": "b"},
            {"id": "a/new", "provider": "a", "release_date": "2026-06-01"},
            {"id": "a/undated", "provider": "a", "release_date": ""}]
    monkeypatch.setattr(codex_app, "_released", lambda row: row.get("release_date") or "")
    order = list(_catalog(home, rows, chosen="b/one"))
    assert order == ["b/one", "a/new", "a/old", "a/undated"]
    path = codex_app.catalog_path(home)
    doc = json.loads(codex_app.catalog_text("b/one", [], rows, home=home))
    doc["models"][1]["my_key"] = 1
    doc["models"][1]["supports_reasoning_summaries"] = True
    path.write_text(json.dumps(doc))
    again = _catalog(home, rows, chosen="b/one")
    assert again["a/new"]["my_key"] == 1 and again["a/new"]["supports_reasoning_summaries"] is True


def test_base_instructions_offline_is_the_bundled_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(codex_app, "_fetch", lambda url: None)
    from openprogram.models.gateway.codex.bundled import PROMPT
    assert codex_app.base_instructions(["0.999.0"]) == PROMPT
    monkeypatch.setattr(codex_app, "_fetch", lambda url: "fetched")
    assert codex_app.base_instructions(["0.999.0"]) == "fetched"


# Requests through the gateway

def test_requests_count_while_open(monkeypatch):
    monkeypatch.setattr(codex_app, "_inflight", {})
    monkeypatch.setattr(codex_app, "_last_end", 0.0)
    end = codex_app.note_request("codex")
    assert codex_app.busy()[0] == 1
    end()
    end()
    inflight, last = codex_app.busy()
    assert inflight == 0 and time.time() - last < 2
    codex_app.note_request("claude")()
    assert codex_app.busy()[0] == 0


# The app-server's restart (codexAppStep)

def _config(home, provider):
    (home / "config.toml").write_text(f'model_provider = "{provider}"\n')


def test_step_ends_the_app_server_once_idle_and_says_when_stuck(home, monkeypatch):
    servers = [11]
    ended, retagged = [], []
    monkeypatch.setattr(codex_app, "app_servers", lambda h: list(servers))
    monkeypatch.setattr(codex_app, "end_server", lambda pid: ended.append(pid))
    monkeypatch.setattr(codex_app, "servers_since", lambda pids: 0.0)
    monkeypatch.setattr(codex_app, "retag_open_threads", lambda h: retagged.append(h) or [])
    monkeypatch.setattr(codex_app, "app_crashed", lambda since: (None, True))
    monkeypatch.setattr(codex_app, "relaunch_on", lambda: False)
    monkeypatch.setattr(codex_app, "app_open", lambda: (True, True))
    now = time.time()
    idle = lambda: (0, now - 100)  # noqa: E731
    _config(home, "openai")
    assert codex_app.step(home, now, idle) == []  # the first look notes the route
    _config(home, "openprogram")
    assert codex_app.step(home, now, lambda: (1, now)) == []  # a request in flight
    assert codex_app.step(home, now, lambda: (0, now - 2)) == []  # one just ended
    assert codex_app.step(home, now, idle) == [11] and retagged == [home]
    # the app started another: done
    servers[:] = [12]
    assert codex_app.step(home, now + 3, idle) == [] and codex_app.problem() == ""
    # an app-server that outlives three ends: the row says so
    _config(home, "openai")
    for at in range(4):
        codex_app.step(home, now + 10 + at, idle)
    assert ended == [11, 12, 12, 12] and "quit it and open it again" in codex_app.problem()


def test_step_waits_for_an_open_turn(home, monkeypatch):
    monkeypatch.setattr(codex_app, "app_servers", lambda h: [11])
    monkeypatch.setattr(codex_app, "end_server", lambda pid: None)
    monkeypatch.setattr(codex_app, "servers_since", lambda pids: 0.0)
    monkeypatch.setattr(codex_app, "retag_open_threads", lambda h: [])
    monkeypatch.setattr(codex_app, "app_crashed", lambda since: (None, True))
    rollout = home / "sessions" / "2026" / "rollout.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"event_msg","payload":{"type":"task_started"}}\n')
    now = time.time()
    idle = lambda: (0, now - 100)  # noqa: E731
    _config(home, "openai")
    codex_app.step(home, now, idle)
    _config(home, "openprogram")
    assert codex_app.step(home, now, idle) == []
    with open(rollout, "a") as fh:
        fh.write('{"type":"event_msg","payload":{"type":"task_complete"}}\n')
    assert codex_app.step(home, now, idle) == [11]


def test_no_app_server_back(home, monkeypatch):
    servers = [11]
    monkeypatch.setattr(codex_app, "app_servers", lambda h: list(servers))
    monkeypatch.setattr(codex_app, "end_server", lambda pid: servers.clear())
    monkeypatch.setattr(codex_app, "servers_since", lambda pids: 0.0)
    monkeypatch.setattr(codex_app, "retag_open_threads", lambda h: [])
    monkeypatch.setattr(codex_app, "app_crashed", lambda since: (None, True))
    monkeypatch.setattr(codex_app, "app_open", lambda: (True, True))
    reopened = []
    monkeypatch.setattr(codex_app, "reopen_windows", lambda: reopened.append(1) or "")
    now = time.time()
    idle = lambda: (0, now - 100)  # noqa: E731
    _config(home, "openai")
    codex_app.step(home, now, idle)
    _config(home, "openprogram")
    assert codex_app.step(home, now, idle) == [11]
    codex_app.step(home, now + 3, idle)
    assert codex_app.problem() == ""  # still waiting
    # off: the row says to reopen it
    monkeypatch.setattr(codex_app, "relaunch_on", lambda: False)
    codex_app.step(home, now + codex_app.BACK_WAIT + 1, idle)
    assert "quit it and open it again" in codex_app.problem()
    # on Windows with the setting: the Store app is reopened
    monkeypatch.setattr(codex_app, "_watch", codex_app._Watch(
        seen=True, route=codex_app.route(home), ended={11: True}, ended_at=now, back_by=now))
    monkeypatch.setattr(codex_app, "relaunch_on", lambda: True)
    monkeypatch.setattr(codex_app.sys, "platform", "win32")
    codex_app.step(home, now + 1, idle)
    assert reopened == [1] and codex_app.problem() == ""


def test_restart_server_ends_only_the_app_server(home, monkeypatch):
    lists = iter([[5], [5], [], [6]])
    ended = []
    monkeypatch.setattr(codex_app, "app_servers", lambda h: next(lists))
    monkeypatch.setattr(codex_app, "end_server", lambda pid: ended.append(pid))
    monkeypatch.setattr(codex_app, "ensure_watching", lambda h: None)
    monkeypatch.setattr(codex_app, "POLL", 0)
    assert codex_app.restart_server(home) == "" and ended == [5]
    monkeypatch.setattr(codex_app, "app_servers", lambda h: [])
    assert "isn't running" in codex_app.restart_server(home)


def test_row_app_is_the_codex_app_restarted_by_its_app_server():
    app = codex_agent.agent().app
    assert app.bundle_id == "com.openai.codex" and app.instance is not None and app.reopen is not None


# Finding the app-servers on Windows and Linux

def test_windows_and_linux_app_servers_are_matched():
    win = r"C:\Users\me\AppData\Local\OpenAI\Codex\bin\codex.exe"
    assert codex_app.is_app_own_server(f'"{win}" app-server --analytics-default-enabled')
    store = r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1.0.0_x64__2p2nqsd0c76g0\app\resources\codex.exe"
    assert codex_app.is_app_own_server(f"{store} app-server")
    assert codex_app.is_app_own_server("/usr/lib/chatgpt/resources/codex app-server")
    assert not codex_app.is_app_own_server(r"C:\tools\codex.exe app-server")
    assert not codex_app.is_app_own_server(f'"{win}" app-server daemon start')


def test_windows_end_takes_the_tree(monkeypatch):
    monkeypatch.setattr(codex_app.sys, "platform", "win32")
    monkeypatch.setattr(codex_app, "_windows_children", lambda pid: [21, 22])
    ended = []
    monkeypatch.setattr(codex_app, "_terminate_windows", lambda pid, code: ended.append((pid, code)))
    codex_app.end_server(20)
    assert ended == [(20, 0), (21, 1), (22, 1)]


def test_windows_counts_every_app_server(home, monkeypatch):
    monkeypatch.setattr(codex_app.sys, "platform", "win32")
    monkeypatch.setattr(codex_app, "processes", lambda: [
        (3, r'"C:\Users\me\AppData\Local\OpenAI\Codex\bin\codex.exe" app-server'),
        (4, r"C:\tools\codex.exe exec x")])
    assert codex_app.app_servers(home) == [3]


def test_log_roots_per_system(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setattr(codex_app.sys, "platform", "win32")
    assert codex_app.log_roots()[0] == tmp_path / "Local" / "Codex" / "Logs"
    monkeypatch.setattr(codex_app.sys, "platform", "linux")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert codex_app.log_roots() == [tmp_path / "state" / "codex" / "logs"]


# Threads (bringBack, codexThreadsLater, t3BringBack, codexRetagOpenThreads)

def _threads_db(home, rows):
    db = home / "state_5.sqlite"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT, cwd TEXT, title TEXT, name TEXT, model TEXT,"
                  " model_provider TEXT, updated_at INTEGER, updated_at_ms INTEGER, originator TEXT,"
                  " archived INTEGER DEFAULT 0, source TEXT, history_mode TEXT)")
        for row in rows:
            c.execute("INSERT INTO threads (id, rollout_path, model, model_provider, originator, source, history_mode)"
                      " VALUES (?, ?, ?, ?, ?, 'vscode', ?)", row)
    return db


def _providers(db):
    with sqlite3.connect(db) as c:
        return dict(c.execute("SELECT id, model_provider FROM threads"))


def _hold(home, thread_id):
    import fcntl
    locks = home / "thread-writer-locks"
    locks.mkdir(exist_ok=True)
    fd = os.open(locks / f"{thread_id}.lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def test_retag_moves_the_chats_the_app_has_open(home):
    rollout = home / "sessions" / "rollout-2026-aaaa-1111.jsonl"
    rollout.parent.mkdir(parents=True)
    meta = '{"type":"session_meta","payload":{"model_provider":"openai","originator":"Codex Desktop"}}\n'
    rollout.write_text(meta)
    db = _threads_db(home, [
        ("aaaa-1111", str(rollout), "gpt-5.5", "openai", "Codex Desktop", ""),
        ("bbbb-2222", "", "gpt-5.5", "openai", "Codex Desktop", "paginated"),
        ("cccc-3333", "", "gpt-5.5", "openai", "Codex Desktop", "paginated"),
    ])
    _config(home, "abcdef")  # an id of openai's length moves in place
    held = [_hold(home, "aaaa-1111"), _hold(home, "bbbb-2222")]
    try:
        assert sorted(codex_app.retag_open_threads(home)) == ["aaaa-1111", "bbbb-2222"]
    finally:
        for fd in held:
            os.close(fd)
    assert _providers(db) == {"aaaa-1111": "abcdef", "bbbb-2222": "abcdef", "cccc-3333": "openai"}
    assert '"model_provider":"abcdef"' in rollout.read_text()


def test_busy_threads_are_moved_later(home, monkeypatch):
    calls = []
    states = iter([True, True, False])
    monkeypatch.setattr(codex_threads, "busy_on", lambda h, p, skip=None, now=None: next(states))
    done = __import__("threading").Event()
    assert codex_app.threads_later(home, "openprogram", again=lambda h: (calls.append(h), done.set()),
                                   wait=0.01, limit=5)
    assert not codex_app.threads_later(home, "openprogram", again=lambda h: None, wait=0.01, limit=5)
    assert done.wait(3) and calls == [home]


def test_bring_back_skips_while_the_gateway_is_named(home, monkeypatch):
    moved = []
    monkeypatch.setattr(codex_threads, "move_provider", lambda *a, **k: moved.append((a, k)) or 0)
    monkeypatch.setattr(codex_threads, "busy_on", lambda *a, **k: False)
    _config(home, "openprogram")
    assert codex_app.bring_back(home) == 0 and moved == []
    (home / "config.toml").write_text('model_provider = "openai"\n[profiles.x]\nmodel_provider = "openprogram"\n')
    assert codex_app.bring_back(home) == 0 and moved == []
    _config(home, "openai")
    codex_app.bring_back(home)
    assert moved[0][0][1] == "openai" and moved[0][1]["from_provider"] == "openprogram"


def test_t3_threads_stay_on_the_gateway(home, tmp_path, monkeypatch):
    settings = tmp_path / "t3" / "userdata" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"providerInstances": {"openprogram-codex": {"config": {"homePath": str(home)}}}}))
    assert codex_app.t3_codex_runs_in(home)
    assert not codex_app.t3_codex_runs_in(tmp_path / "elsewhere")
    settings.write_text("{not json")
    assert codex_app.t3_codex_runs_in(home)
    settings.write_text(json.dumps({"providerInstances": {"openprogram-codex": {"config": {}}}}))
    db = _threads_db(home, [
        ("aaaa-1", "", "deepseek/x", "openprogram", "Codex Desktop", ""),
        ("bbbb-2", "", "deepseek/x", "openprogram", "T3 Code", ""),
        ("cccc-3", "", "deepseek/x", "openai", "T3 Code", ""),
    ])
    _config(home, "openai")
    codex_app.bring_back(home)
    assert _providers(db) == {"aaaa-1": "openai", "bbbb-2": "openprogram", "cccc-3": "openprogram"}
    assert codex_app.t3_started("t3 code") and not codex_app.t3_started("Codex Desktop")


# Codex's ChatGPT sign-in and the provider table

def test_chatgpt_sign_in_read_locally(home):
    assert codex_app.chatgpt_signed_in(home) == (False, True)
    (home / "auth.json").write_text(json.dumps({"tokens": {"access_token": "t"}}))
    assert codex_app.chatgpt_signed_in(home) == (True, True)
    (home / "config.toml").write_text('forced_login_method = "api"\n')
    assert codex_app.chatgpt_signed_in(home) == (False, True)
    # kept in the keychain item (codex_store): read there, none signed out
    (home / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n')
    assert codex_app.chatgpt_signed_in(home) == (False, True)
    # Codex's encrypted storage, which isn't read: not signed in, as magpie has it
    (home / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n[features]\nsecret_auth_storage = true\n')
    assert codex_app.chatgpt_signed_in(home) == (False, True)


@pytest.fixture
def wired(home, monkeypatch):
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url", lambda stable=False: "http://127.0.0.1:18100")
    monkeypatch.setattr(codex_app, "base_instructions", lambda _versions: "You are Codex.")
    monkeypatch.setattr(codex_app, "restart_app", lambda home: None)
    monkeypatch.setattr(codex_app, "move_history", lambda *a: 0)
    monkeypatch.setattr("openprogram.models.gateway.conversion.enabled_model_refs", lambda: [
        {"id": "deepseek/deepseek-chat", "name": "DeepSeek Chat", "provider": "deepseek", "context_window": 128000,
         "thinking_levels": ["high", "max"]},
        {"id": "openrouter/x", "name": "X", "provider": "openrouter", "context_window": None,
         "thinking_levels": ["minimal", "low"]},
    ])
    monkeypatch.setattr(codex_agent, "codex_readers", lambda: [codex_agent.CodexReader("cli", "0.170.0")])
    return home


def test_connect_keeps_the_apps_chatgpt_account(wired):
    from openprogram.models.gateway.agents import engine
    (wired / "auth.json").write_text(json.dumps({"tokens": {"access_token": "t"}}))
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    table = tomllib.loads((wired / "config.toml").read_text())["model_providers"]["openprogram"]
    assert table["requires_openai_auth"] is True
    assert "t" not in table.values()  # the sign-in is never written anywhere


def test_a_users_false_stays(wired):
    from openprogram.models.gateway.agents import engine
    (wired / "auth.json").write_text(json.dumps({"tokens": {"access_token": "t"}}))
    (wired / "config.toml").write_text("[model_providers.openprogram]\nrequires_openai_auth = false\n")
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    table = tomllib.loads((wired / "config.toml").read_text())["model_providers"]["openprogram"]
    assert table["requires_openai_auth"] is False


def test_effort_settles_and_the_app_offers_the_models_efforts(wired):
    from openprogram.models.gateway.agents import engine
    (wired / "config.toml").write_text('model_reasoning_effort = "xhigh"\n')
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    doc = tomllib.loads((wired / "config.toml").read_text())
    assert doc["model_reasoning_effort"] == "max"
    assert doc["desktop"]["enabled-reasoning-efforts"] == [
        "low", "medium", "high", "xhigh", "ultra", "persistent", "minimal", "max"]
    engine.disconnect("codex")
    assert tomllib.loads((wired / "config.toml").read_text())["model_reasoning_effort"] == "xhigh"


def test_a_users_desktop_efforts_get_only_whats_missing(wired):
    from openprogram.models.gateway.agents import engine
    (wired / "config.toml").write_text('[desktop]\nenabled-reasoning-efforts = ["high", "low"]\nother = 1\n')
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    desktop = tomllib.loads((wired / "config.toml").read_text())["desktop"]
    assert desktop == {"enabled-reasoning-efforts": ["high", "low", "minimal", "max", "ultra"], "other": 1}


# Detection (codexOnlyCindys)

def test_codex_installations_are_detected_independently(tmp_path, monkeypatch):
    from openprogram.models.gateway.agents import codex_cli
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    codex_agent.home().mkdir()
    codex_agent.config_path().touch()
    monkeypatch.setattr(codex_cli, "find_tool", lambda name: "")
    monkeypatch.setattr("openprogram.models.gateway.agents.base.Agent.has_app", lambda self: False)
    assert not codex_agent.agent().installed() and not codex_cli.agent().installed()
    monkeypatch.setattr(codex_cli, "find_tool", lambda name: "/bin/codex")
    assert not codex_agent.agent().installed() and codex_cli.agent().installed()
    monkeypatch.setattr("openprogram.models.gateway.agents.base.Agent.has_app", lambda self: True)
    assert codex_agent.agent().installed() and codex_cli.agent().installed()


# The Codex app's projects (codex_projects_test.go)

def _token(user, account):
    import base64
    body = base64.urlsafe_b64encode(json.dumps({"https://api.openai.com/auth": {
        "chatgpt_user_id": user, "chatgpt_account_id": account}}).encode()).decode().rstrip("=")
    return f"h.{body}.s"


def test_projects_shared_between_the_apps_accounts(tmp_path):
    from openprogram.models.gateway.codex import projects as cp
    home, record = tmp_path / "codex", tmp_path / "record.json"
    home.mkdir()
    auth = {"tokens": {"id_token": _token("u2", "a2")}}
    key2 = cp.owner_key(auth)
    p1 = {"rootPaths": ["/work/one"], "chatGptBacking": {"accountId": "a1", "userId": "u1"}}
    state = {"local-projects": {"p1": p1, "g-p-x": {"rootPaths": []}}, "project-order": ["p1"],
             "pinned-project-ids": ["p1"], "other": 1,
             cp.RENDERER_KEY: {"owner": "o1", "inactive": {
                 "o3": {"atoms": {}, "globals": {"local-projects": {"p3": {"rootPaths": ["/work/three"]},
                                                                    "p9": {"rootPaths": ["/work/one"]}}}}}}}
    cp.state_path(home).write_text(json.dumps(state))
    assert cp.share(home, [auth], record) == 2  # o3 has every folder already
    doc = json.loads(cp.state_path(home).read_text())
    assert set(doc["local-projects"]) == {"p1", "g-p-x", "p3"} and doc["other"] == 1
    inactive = doc[cp.RENDERER_KEY]["inactive"]
    three = inactive["o3"]["globals"]
    assert set(three["local-projects"]) == {"p3", "p9"}  # /work/one is p9 there already
    assert doc["pinned-project-ids"] == ["p1"]
    two = inactive[key2]["globals"]["local-projects"]
    assert set(two) == {"p1", "p3"} and "chatGptBacking" not in two["p1"]  # another account's tie dropped
    assert cp.state_path(home).with_name(".codex-global-state.json" + cp.BACKUP_SUFFIX).exists()
    # the user removes p3 on the owner: it goes from every account
    doc["local-projects"].pop("p3")
    cp.state_path(home).write_text(json.dumps(doc))
    cp.share(home, [auth], record)
    doc = json.loads(cp.state_path(home).read_text())
    assert "p3" not in doc[cp.RENDERER_KEY]["inactive"]["o3"]["globals"]["local-projects"]
    assert "p3" not in doc[cp.RENDERER_KEY]["inactive"][key2]["globals"]["local-projects"]


def test_projects_left_alone_when_unknown(tmp_path):
    from openprogram.models.gateway.codex import projects as cp
    cp.state_path(tmp_path).write_text('{"a": 1}')
    assert cp.share(tmp_path, [], tmp_path / "r.json") == 0
    cp.state_path(tmp_path).write_text("[1]")
    with pytest.raises(cp.StateUnknown):
        cp.share(tmp_path, [], tmp_path / "r.json")


def test_quit_hook_shares_the_codex_apps_projects(monkeypatch):
    from openprogram.models.gateway.codex import projects as codex_projects
    called = []
    monkeypatch.setattr(codex_projects, "app_closed", lambda home=None: called.append(1))
    codex_app.app_quit_done("claude_desktop")
    codex_app.app_quit_done("codex")
    assert called == [1]


def test_route_caches_unchanged_config_and_reloads_on_change(home, monkeypatch):
    _config(home, "openai")
    with codex_app._route_cache_lock:
        codex_app._route_cache.clear()
    loads = 0
    real_loads = tomllib.loads

    def counted_loads(text: str):
        nonlocal loads
        loads += 1
        return real_loads(text)

    monkeypatch.setattr(tomllib, "loads", counted_loads)
    first = codex_app.route(home)
    second = codex_app.route(home)
    assert first == second and loads == 1

    _config(home, "openprogram")
    st = (home / "config.toml").stat()
    os.utime(home / "config.toml", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    third = codex_app.route(home)
    assert third != first and loads == 2
