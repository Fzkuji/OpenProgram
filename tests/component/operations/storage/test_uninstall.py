"""Uninstalling keeps the data unless told otherwise, and touches nothing that is not this install's."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from openprogram.interfaces.cli.commands.maintenance import uninstall as command
from openprogram.interfaces.cli.parser import build_parser
from openprogram.operations.self_update.versions import users
from openprogram.operations.storage import uninstall


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    state = home / ".openprogram"
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "local"))
    monkeypatch.setenv("APPDATA", str(home / "roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    for name in ("OPENPROGRAM_PROFILE", "OPENPROGRAM_DATA_DIR", "OPENPROGRAM_BIN_DIR", "ZDOTDIR"):
        monkeypatch.delenv(name, raising=False)
    (state / "conversations" / "one").mkdir(parents=True)
    (state / "config.json").write_text("{}", encoding="utf-8")
    (state / "runtime" / "versions" / "v1").mkdir(parents=True)
    (state / "runtime" / "current").write_text("v1", encoding="utf-8")
    launcher = uninstall._commands()[0]
    launcher.parent.mkdir(parents=True)
    launcher.write_text(f"exec '{state / 'runtime' / 'bin' / 'openprogram'}' \"$@\"\n", encoding="utf-8")
    return home


@pytest.fixture
def done(home, monkeypatch) -> list:
    """What reaches the operating system and other Apps is noted instead."""
    noted: list = []
    monkeypatch.setattr(uninstall, "_stop", lambda _problems: noted.append("stopped") or True)
    monkeypatch.setattr(uninstall, "_disconnect", lambda: noted.append("disconnected") or [])
    monkeypatch.setattr(uninstall, "_forget_windows_path", lambda folder: noted.append(("path", folder)))
    monkeypatch.setattr(uninstall, "_delete_afterwards", lambda paths, empty: noted.append(("later", paths, empty)))
    return noted


def _run(*arguments: str) -> int:
    return command.cmd_uninstall(build_parser().parse_args(["uninstall", *arguments]))


def test_the_data_is_kept_by_default(home, done, capsys):
    state = home / ".openprogram"
    assert _run("--yes") == 0

    assert (state / "config.json").exists() and (state / "conversations" / "one").exists()
    assert not uninstall._commands()[0].exists()
    assert done[:2] == ["stopped", "disconnected"] and ("later", [state / "runtime"], None) in done
    assert f"Your data stays in {state}." in capsys.readouterr().out


def test_of_the_keychain_only_the_key_openprogram_saved_for_zed_is_taken_out(home, monkeypatch):
    """agy keeps its Google sign-in there itself; whichever account it is on, it stays as it is."""
    from openprogram.host._platform import keychain as system
    from openprogram.models.gateway import kept_picks, stash
    from openprogram.models.gateway.agents import agy_keyring, keychain

    reached: list = []
    monkeypatch.setattr(system, "_run", lambda args, line=None: reached.append(list(args))
                        or subprocess.CompletedProcess(args, 0, "", ""))
    monkeypatch.setattr(keychain, "ALLOW_IN_TESTS", True)
    monkeypatch.setattr(agy_keyring, "keyring_here", agy_keyring.MacKeychain)
    monkeypatch.setattr(uninstall, "_stop", lambda _problems: True)
    monkeypatch.setattr(uninstall, "_delete_afterwards", lambda paths, empty: None)
    monkeypatch.setattr(uninstall, "_forget_windows_path", lambda folder: None)
    kept_picks.keep("agy", {"switch_only": "on", "account": "someone@example.com"})
    for agent in ("zed", "agy"):
        stash.put(agent, {"files": {}, "values": {}})
    assert _run("--yes") == 0 and reached == [], "Zed's own key, which OpenProgram did not save"

    stash.put("zed", {"files": {}, "values": {}})
    kept_picks.keep("zed", {"keychain": "on", "saved": "http://127.0.0.1:18100/openai/v1 mark"})
    assert _run("--yes") == 0
    assert reached == [["delete-internet-password", "-s", "http://127.0.0.1:18100/openai/v1", "-a", "Bearer"]]


def test_nobody_to_ask_and_no_yes_removes_nothing(home, done, capsys):
    assert _run("--remove-data") == 2 and done == []
    assert "Add --yes" in capsys.readouterr().err


@pytest.mark.parametrize("answers, kept, ends", [
    (["n"], True, 0), (["y", ""], True, 0), (["y", "yes"], True, 0), (["y", "DELETE"], False, 0),
])
def test_deleting_takes_a_typed_word(home, done, monkeypatch, capsys, answers, kept, ends):
    said = iter(answers)
    asked: list[str] = []
    monkeypatch.setattr("openprogram.interfaces.cli.terminal.is_tty", lambda _stream: True)
    monkeypatch.setattr("builtins.input", lambda question="": asked.append(question) or next(said))
    state = home / ".openprogram"

    assert _run() == ends

    assert (state / "config.json").exists() is kept
    assert (state / "runtime").exists(), "this command runs from it, so it goes after its end"
    assert bool(done) is (answers[0] == "y")
    out = capsys.readouterr().out
    assert str(state) in out
    if len(answers) > 1:
        assert "1 conversation with its files" in out and "the backups in it" in out


def test_with_the_data_the_app_folder_goes_and_other_profiles_stay(home, done, monkeypatch, capsys):
    app = home / "app-data"
    (app / "IndexedDB").mkdir(parents=True)
    monkeypatch.setattr("openprogram.operations.storage.report.app_data_folder", lambda: str(app))
    other = home / ".openprogram-dev"
    other.mkdir()
    state = home / ".openprogram"

    assert _run("--yes", "--remove-data") == 0

    assert [path.name for path in state.iterdir()] == ["runtime"] and not app.exists() and other.exists()
    assert ("later", [state / "runtime"], state) in done
    assert f"Another profile keeps its data in {other}." in capsys.readouterr().out


def test_versions_another_app_uses_stay(home, done, tmp_path, capsys):
    app = tmp_path / "OpenProgram.app"
    app.mkdir()
    store = home / ".openprogram" / "runtime"
    users.register(store, "app", str(app))
    assert _run("--yes") == 0
    assert not [one for one in done if one[0] == "later"] and store.exists()
    assert f"The App itself is still installed: {app}" in capsys.readouterr().out


def test_an_open_app_is_closed_first(home, done, capsys):
    record = {"pid": os.getpid(), "shell": "1", "versionId": "v1"}
    (home / ".openprogram" / "runtime" / "shell.json").write_text(json.dumps(record), encoding="utf-8")
    assert _run("--yes") == 1 and done == []
    assert "Quit it" in capsys.readouterr().err


def test_data_stays_while_another_app_cannot_be_put_back(home, done, monkeypatch, capsys):
    monkeypatch.setattr(uninstall, "_disconnect", lambda: ["claude_desktop: it is gone"])
    assert _run("--yes", "--remove-data") == 1
    assert (home / ".openprogram" / "config.json").exists()
    assert "claude_desktop: it is gone" in capsys.readouterr().err


def test_a_folder_somebody_chose_is_never_deleted(home, done, tmp_path, monkeypatch, capsys):
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    (chosen / "thesis.txt").write_text("mine", encoding="utf-8")
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(chosen))
    assert _run("--yes", "--remove-data") == 1
    assert (chosen / "thesis.txt").exists() and "Delete it yourself" in capsys.readouterr().err


def test_nothing_is_deleted_while_the_background_service_runs(home, done, monkeypatch, capsys):
    monkeypatch.undo()      # the real ``_stop``
    for name, value in (("HOME", str(home)), ("USERPROFILE", str(home)), ("LOCALAPPDATA", str(home / "local"))):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("openprogram.operations.worker.services.is_installed", lambda: False)
    monkeypatch.setattr("openprogram.operations.worker.lifecycle.stop_worker", lambda: 1)
    monkeypatch.setattr(uninstall, "_disconnect", lambda: pytest.fail("went on"))

    assert _run("--yes", "--remove-data") == 1

    assert (home / ".openprogram" / "config.json").exists() and uninstall._commands()[0].exists()
    assert "could not be stopped, so nothing was deleted" in capsys.readouterr().err


def test_a_file_that_stays_is_named(home, done, monkeypatch, capsys):
    monkeypatch.setattr("openprogram.operations.self_update.versions.removal.remove_tree",
                        lambda path: [str(path)] if path.name == "config.json" else [])
    assert _run("--yes", "--remove-data") == 1
    said = capsys.readouterr()
    assert "except the files named below" in said.out and "config.json" in said.err


def test_only_the_installers_line_leaves_the_shell_profile():
    before = 'alias a=b\nexport PATH="$HOME/.local/bin:$PATH" # Added by the OpenProgram installer\nexport PATH="/x:$PATH"'
    assert uninstall.without_mark(before) == 'alias a=b\nexport PATH="/x:$PATH"'


def test_only_its_folder_leaves_the_windows_path(monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\a\AppData\Local")
    folder = r"C:\Users\a\AppData\Local\OpenProgram\bin"
    value = r"%JAVA_HOME%\bin;C:\Users\A\AppData\Local\OpenProgram\bin\;C:\Tools"
    assert uninstall.without_folder(value, folder) == r"%JAVA_HOME%\bin;C:\Tools"


def test_the_versions_go_once_the_command_has_ended(tmp_path):
    state = tmp_path / "with space & %PATH%"
    held = state / "runtime"
    deep = held / ("d" * 60) / ("e" * 60) / ("f" * 60)
    from openprogram.host._platform.filesystem import filesystem_path
    os.makedirs(filesystem_path(deep))
    file = Path(filesystem_path(deep / "file.txt"))
    file.write_text("x", encoding="utf-8")
    os.chmod(file, 0o444)
    script = ("import sys\nfrom pathlib import Path\nfrom openprogram.operations.storage import uninstall\n"
              "uninstall._delete_afterwards([Path(sys.argv[1])], Path(sys.argv[2]))\n"
              "assert Path(sys.argv[1]).exists()\n")
    subprocess.run([sys.executable, "-c", script, str(held), str(state)], check=True, timeout=60)
    deadline = time.monotonic() + 40
    while state.exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not state.exists()
