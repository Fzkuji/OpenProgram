"""A harness reading is answered from what was last read; an old one is read again behind it."""
import sys
import threading
import time

import pytest

from openprogram.runtime.harnesses import kept, launch, models


def test_old_reading_is_answered_and_read_again(monkeypatch):
    calls = []
    again = threading.Event()

    def reader():
        calls.append(1)
        if len(calls) > 1:
            again.set()
        return {"id": "codex", "n": len(calls)}

    monkeypatch.setitem(models._READERS, "codex", reader)
    models.forget()
    assert models.read_harness("codex")["n"] == 1
    assert models.read_harness("codex")["n"] == 1 and len(calls) == 1

    with models._cache_lock:
        stamp, entry = models._cache["codex"]
        models._cache["codex"] = (stamp - models.CACHE_SECONDS - 1, entry)
    began = time.monotonic()
    assert models.read_harness("codex")["n"] == 1
    assert time.monotonic() - began < 0.5
    assert again.wait(2)
    deadline = time.monotonic() + 2
    while models.read_harness("codex")["n"] != 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert models.read_harness("codex")["n"] == 2
    models.forget()


@pytest.fixture
def worker(tmp_path, monkeypatch):
    """This process as a Worker over ``tmp_path``; calling it starts the next one."""
    program = tmp_path / "codex"
    program.write_text("1")
    monkeypatch.setattr("openprogram.runtime.harnesses.codex.client.binary_path", lambda: str(program))
    monkeypatch.setattr("openprogram.runtime.harnesses.codex.client.codex_home", lambda _env=None: str(tmp_path / "home"))
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(kept, "in_worker", lambda: True)
    monkeypatch.setattr(models, "_seen_options", {})

    def start():
        models.forget()
        # The next process can take up persisted readings, but has not
        # received the model options of a live session in this process.
        models._seen_options.clear()
        launch._versions.clear()
        return program

    yield start
    start()


def _entry(name):
    return {"id": "codex", "installed": True, "models": [{"id": name}]}


def test_the_next_worker_answers_what_the_last_one_read(worker, monkeypatch):
    """The first listing after a start answers at once, and is read again behind the answer."""
    program = worker()
    may, said, told = threading.Event(), ["old"], threading.Event()
    frames = []

    def reader():
        assert may.wait(10)
        return _entry(said[0])

    monkeypatch.setitem(models._READERS, "codex", reader)
    monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", lambda frame: (frames.append(frame), told.set()))
    may.set()
    assert models.read_harness("codex")["models"] == [{"id": "old"}]

    worker()
    may.clear()
    said[0] = "new"
    assert models.read_harness("codex")["models"] == [{"id": "old"}]  # while the agent has not answered
    may.set()
    assert told.wait(10) and frames == [{"type": "agent_settings_changed", "data": {}}]
    assert models.read_harness("codex")["models"] == [{"id": "new"}]

    # Another program is another agent: what the last one said is no answer.
    worker()
    program.write_text("22")
    said[0] = "updated"
    assert models.read_harness("codex")["models"] == [{"id": "updated"}]


def test_a_start_reads_no_agent_until_a_list_shows_it(worker, monkeypatch):
    """The start of a Worker takes up what the last one read. An agent's program can renew a sign-in, ask
    for the keychain and write into its own folder, so none runs before the person asks."""
    read = []

    def reader(harness_id):
        def run():
            read.append(harness_id)
            return {**_entry("now"), "id": harness_id, "provider": f"{harness_id}-harness"}
        return run

    worker()
    monkeypatch.setattr(models, "_READERS", {name: reader(name) for name in ("codex", "deepseek-harness", "goose")})
    monkeypatch.setattr(models, "_stamp", lambda _harness_id: ["same"])
    kept.put("codex", ["same"], {"entry": {**_entry("before"), "provider": "codex-harness"}})
    models.take_up_kept()
    models.read_all_again()  # the login shell said another PATH
    assert read == []
    assert models.cached_harness("codex-harness")["models"] == [{"id": "before"}]
    assert models.cached_harness("deepseek-harness-harness") is None

    told = _told(monkeypatch)
    assert [row["models"][0]["id"] for row in models.list_harnesses(only="codex")] == ["before"]
    assert told.wait(10) and read == ["codex"]
    assert [row["models"][0]["id"] for row in models.list_harnesses()] == ["now"] * 3
    assert sorted(read) == ["codex", "deepseek-harness", "goose"]
    assert models.list_harnesses(only="gone") == []


def test_a_model_that_asks_for_the_list_starts_no_agent(worker, monkeypatch):
    from openprogram.programs.tools.agents.send_message.manage_session.manage_session import _action_harnesses
    from openprogram.runtime.harnesses.claude_code import account

    read = []

    def reader(harness_id):
        return lambda: read.append(harness_id) or {**_entry("now"), "id": harness_id, "provider": f"{harness_id}-harness"}

    worker()
    monkeypatch.setattr("openprogram.runtime.harnesses.machine.of_session", lambda _session_id: None)
    monkeypatch.setattr(account, "read", lambda *_a: read.append("account"))
    monkeypatch.setattr(models, "_read_added_agents", lambda: None)
    monkeypatch.setattr(models, "_READERS", {name: reader(name) for name in ("codex", "claude-code", "goose")})
    with models._cache_lock:  # read long ago: a list the person opens would read them again
        for name in ("codex", "claude-code"):
            models._cache[name] = (time.monotonic() - models.CACHE_SECONDS - 1,
                                   {**_entry("before"), "id": name, "provider": f"{name}-harness"})
    listed = _action_harnesses(False)
    assert listed.count("models=[before]") == 2 and "- goose (Goose) [not read yet]" in listed
    assert not [thread for thread in threading.enumerate() if thread.name.startswith("harness-read-")]
    assert read == []

    assert _action_harnesses(True).count("models=[now]") == 3
    assert {"codex", "claude-code", "goose"} <= set(read)


def test_a_reading_that_failed_is_not_kept(worker, monkeypatch):
    worker()
    monkeypatch.setitem(models._READERS, "codex", lambda: {**_entry("one"), "error": "not_started"})
    models.read_harness("codex")
    worker()
    monkeypatch.setitem(models._READERS, "codex", lambda: _entry("two"))
    assert models.read_harness("codex")["models"] == [{"id": "two"}]


def test_a_version_said_last_is_answered_and_a_reading_asks_again(worker):
    """The file can be a version manager's launcher, the same one when the program behind it is updated."""
    program = worker()
    said = ["1.1"]
    asked = []

    def ask(path):
        asked.append(path)
        return said[0]

    assert launch.version_of(str(program), ask) == launch.version_of(str(program), ask) == "1.1" and len(asked) == 1
    worker()
    said[0] = "1.2"
    assert launch.version_of(str(program), ask) == "1.1" and len(asked) == 1  # nobody waits for a process
    assert launch.ask_version(str(program), ask) == "1.2"
    worker()
    said[0] = ""
    assert launch.ask_version(str(program), ask) == "1.2"  # it did not say this time
    program.write_text("another")
    assert launch.ask_version(str(program), ask) == ""
    program.unlink()
    assert launch.version_of(str(program), ask) == ""


def _told(monkeypatch):
    told = threading.Event()
    monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", lambda _frame: told.set())
    return told


@pytest.mark.skipif(sys.platform == "win32", reason="a shell script stands for the version manager's launcher")
@pytest.mark.parametrize("harness_id, variable, client", [
    ("cursor", "CURSOR_AGENT_BINARY", "cursor"), ("hermes", "HERMES_BINARY", "hermes"),
    ("gemini-cli", "GEMINI_CLI_BINARY", "gemini_cli")])
def test_a_program_updated_behind_its_launcher_has_its_new_version(
        worker, tmp_path, monkeypatch, harness_id, variable, client):
    launcher, version = tmp_path / client, tmp_path / "version"
    launcher.write_text(f'#!/bin/sh\ncat "{version}"\n')
    launcher.chmod(0o755)
    version.write_text("1.0.0")
    monkeypatch.setenv(variable, str(launcher))
    worker()
    assert models.read_harness(harness_id)["version"] == "1.0.0"
    told = _told(monkeypatch)
    worker()
    version.write_text("2.0.0")
    assert models.read_harness(harness_id)["version"] == "1.0.0"  # the last Worker's reading, at once
    assert told.wait(20) and models.read_harness(harness_id)["version"] == "2.0.0"
    version.write_text("3.0.0")
    monkeypatch.setattr(launch, "_REPEATED_SECONDS", 0.0)
    with models._cache_lock:  # an older reading than the one a refresh lets stand
        models._cache[harness_id] = (time.monotonic() - 2, models._cache[harness_id][1])
    assert models.read_harness(harness_id, refresh=True)["version"] == "3.0.0"


@pytest.mark.skipif(sys.platform == "win32", reason="shell scripts stand for the version managers' launchers")
def test_the_newest_claude_code_is_chosen_by_what_each_says_now(worker, tmp_path, monkeypatch):
    from openprogram.runtime.harnesses.claude_code import client

    launchers = []
    for name in ("one", "two"):
        launcher = tmp_path / name / "claude"
        launcher.parent.mkdir()
        launcher.write_text(f'#!/bin/sh\ncat "{launcher.parent}/version"\n')
        launcher.chmod(0o755)
        (launcher.parent / "version").write_text("2.1.0" if name == "one" else "2.0.0")
        launchers.append(str(launcher))
    monkeypatch.delenv("OPENPROGRAM_CLAUDE_BINARY", raising=False)
    monkeypatch.setattr(client, "installs", lambda: launchers)
    monkeypatch.setattr(client, "read_listing", lambda _binary: {"models": [{"value": "default"}]})
    worker()
    assert models.read_claude_code()["version"] == "2.1.0" and client.binary_path() == launchers[0]
    (tmp_path / "two" / "version").write_text("2.2.0")
    worker()
    assert client.binary_path() == launchers[0]  # a turn waits for no process
    assert models.read_claude_code()["version"] == "2.2.0" and client.binary_path() == launchers[1]


def test_deepseek_is_asked_for_its_models_in_each_worker(worker, tmp_path, monkeypatch):
    """What offers its models can change in no file the reading is kept by."""
    from openprogram.runtime.harnesses.deepseek import client

    program = worker()
    offered = ["own:base"]

    class Server:
        def request(self, method, _params, timeout):
            return {"configOptions": list(offered)} if method == "session/new" else {}

        def close(self):
            pass

    monkeypatch.setattr(client, "binary_path", lambda: str(program))
    monkeypatch.setattr(client, "dsh_home", lambda: tmp_path / "dsh")
    monkeypatch.setattr(client, "start_acp_server", Server)
    monkeypatch.setattr(client, "read_options", lambda options: ([{"id": name} for name in options], [], None))
    assert models.read_harness("deepseek-harness")["models"] == [{"id": "own:base"}]

    told = _told(monkeypatch)
    worker()
    offered.append("own:added")
    assert models.read_harness("deepseek-harness")["models"] == [{"id": "own:base"}]
    assert told.wait(10)
    assert models.read_harness("deepseek-harness")["models"] == [{"id": "own:base"}, {"id": "own:added"}]

    before = models._stamp("deepseek-harness")
    (tmp_path / "dsh").mkdir()
    (tmp_path / "dsh" / "cordis.patch.yml").write_text("[]")
    assert models._stamp("deepseek-harness") != before


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no login shell")
def test_an_agent_on_the_login_shells_new_path_is_found(worker, tmp_path, monkeypatch):
    """What sets the PATH can be a file no stamp names: the kept PATH is an old one until the shell answers."""
    from openprogram.runtime.harnesses.claude_code import client

    folder = tmp_path / "tools"
    folder.mkdir()
    (folder / "hermes").write_text("#!/bin/sh\necho 1.0.0\n")
    (folder / "hermes").chmod(0o755)
    answers, looked = threading.Event(), threading.Event()

    def shell():
        assert answers.wait(10)
        return [str(folder)]

    def slow():
        """A reading that looked on the PATH before, and ends after the shell's answer."""
        found = client.which_in_login_shell("hermes")
        looked.set()
        if found is None:
            assert answers.wait(10)
            while client._login_dirs() != [str(folder)]:
                time.sleep(0.005)
        return {"id": "codex", "installed": found is not None, "models": [{"id": "one"}]}

    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.delenv("HERMES_BINARY", raising=False)
    monkeypatch.setattr("openprogram.runtime.harnesses.hermes.client._found", {})
    monkeypatch.setattr(client, "_login", (0.0, []))
    monkeypatch.setattr(client, "_login_changed", 0.0)
    monkeypatch.setattr(client, "_shell_path", shell)
    monkeypatch.setitem(models._READERS, "codex", slow)
    told = _told(monkeypatch)
    worker()
    kept.put("login-path", client._login_stamp(), ["/usr/bin"])
    assert models.read_harness("hermes")["installed"] is False
    reading = threading.Thread(target=models.read_harness, args=("codex",))
    reading.start()
    assert looked.wait(10)
    answers.set()
    assert told.wait(10)
    reading.join(10)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not (
            models.read_harness("hermes")["installed"] and models.read_harness("codex")["installed"]):
        time.sleep(0.01)
    assert models.read_harness("hermes")["version"] == "1.0.0"
    assert models.read_harness("codex")["installed"] is True


def test_codex_is_asked_everything_side_by_side(worker, monkeypatch):
    """Version, newest release, account, settings and models: none waits for another's answer."""
    program = worker()
    together = threading.Barrier(5)

    class Server:
        def listen(self, _handler):
            pass

        def request(self, method, _params, timeout):
            if method == "account/rateLimits/read":  # asked for the usage page; no part of the reading
                return {}
            together.wait(10)
            return {"account/read": {"account": {"type": "chatgpt", "planType": "pro"}}, "config/read": {"config": {}},
                    "model/list": {"data": []}}[method]

        def close(self):
            pass

    def beside(answer):
        def ask(_binary):
            together.wait(10)
            return answer
        return ask

    client = "openprogram.runtime.harnesses.codex.client"
    monkeypatch.setattr(f"{client}.start_app_server", Server)
    monkeypatch.setattr(f"{client}.binary_version", beside("0.1.0"))
    monkeypatch.setattr("openprogram.runtime.harnesses.codex.maintenance.latest_for", beside(None))
    monkeypatch.setattr("openprogram.runtime.harnesses.codex.maintenance.update_info", lambda *_: {})
    entry = models.read_codex()
    assert program.exists()
    assert (entry["version"], entry["signedIn"], entry["account"], entry["plan"]) == ("0.1.0", True, "chatgpt", "pro")


def test_read_codex_joins_configured_future_before_closing_on_error(monkeypatch):
    from openprogram.runtime.harnesses import models
    from openprogram.runtime.harnesses.codex.client import AppServerError

    events: list[str] = []

    class Server:
        def request(self, method, _params, timeout=0):
            if method == "model/list":
                raise AppServerError("model list failed")
            if method == "config/read":
                import time
                time.sleep(0.05)
                events.append("config_done")
                return {"config": {}}
            if method == "account/read":
                return {"account": {"type": "chatgpt"}}
            return {}

        def close(self):
            events.append("closed")

    client = "openprogram.runtime.harnesses.codex.client"
    monkeypatch.setattr(f"{client}.binary_path", lambda: "/bin/codex")
    monkeypatch.setattr(f"{client}.binary_version", lambda *_: "0.1.0")
    monkeypatch.setattr(f"{client}.start_app_server", Server)
    monkeypatch.setattr("openprogram.runtime.harnesses.codex.rate_limits.watch",
                        lambda *_: type("L", (), {"join": lambda self: None})())
    monkeypatch.setattr("openprogram.runtime.harnesses.codex.maintenance.latest_for", lambda *_: None)
    monkeypatch.setattr(models, "_close_behind", lambda fn: fn())

    entry = models.read_codex()
    assert entry["version"] == "0.1.0"
    assert entry["models"] == []
    assert events.index("closed") > events.index("config_done") if "config_done" in events else "closed" in events


def test_read_claude_code_does_not_mask_claude_error_with_version_failure(monkeypatch):
    from openprogram.runtime.harnesses import models
    from openprogram.runtime.harnesses.claude_code import account, client

    monkeypatch.setattr(client, "binary_path", lambda **_kw: "/bin/claude")
    monkeypatch.setattr(client, "installed_version", lambda *_: (_ for _ in ()).throw(OSError("stat failed")))
    monkeypatch.setattr(client, "ask_version", lambda *_: (_ for _ in ()).throw(OSError("exec failed")))
    monkeypatch.setattr(client, "read_listing", lambda *_a, **_kw: (_ for _ in ()).throw(client.ClaudeError("boom")))
    monkeypatch.setattr(account, "mark", lambda: "m1")
    monkeypatch.setattr(account, "keep", lambda *_a: None)

    entry = models.read_claude_code()
    assert entry["error"] == "not_started"
    assert entry["version"] == ""

