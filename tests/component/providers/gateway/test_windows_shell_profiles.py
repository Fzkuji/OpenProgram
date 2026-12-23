"""The functions codex and agy in PowerShell's profiles: in the Documents
folder Windows keeps, wherever it is, and out of the profiles PowerShell
doesn't read (``shellfn.py``)."""
from __future__ import annotations

import sys

import pytest

from openprogram.models.gateway.agents import agy, codex_cli, engine, lifecycle, shellfn, user_folders
from tests.component.providers.gateway.test_agent_codex_parity import homes  # noqa: F401

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="PowerShell's profiles")

SEVEN = r"PowerShell\Microsoft.PowerShell_profile.ps1"
FIVE = r"WindowsPowerShell\Microsoft.PowerShell_profile.ps1"


@pytest.fixture
def windows(tmp_path, monkeypatch):
    """A home whose Documents folder is outside it, Windows PowerShell running
    profiles, and no PowerShell 7. ``policy`` in the returned dict is its
    execution policy."""
    home = tmp_path / "home"
    docs = tmp_path / "OneDrive" / "文档"
    home.mkdir()
    docs.mkdir(parents=True)
    state = {"home": home, "docs": docs, "policy": "RemoteSigned"}
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr(user_folders, "known_folder", lambda kind: (str(state["docs"]), str(home)))
    monkeypatch.setattr(shellfn, "_windows_policy", lambda root, key: "" if "Policies" in key else state["policy"])
    return state


def _body(kind, prog):
    return "function agy { }"


def test_the_function_goes_where_powershell_reads_it_and_out_of_where_it_does_not(windows) -> None:
    good, wrong = windows["docs"] / FIVE, windows["home"] / "Documents" / FIVE
    old = [shellfn.Profile("powershell", wrong, True)]
    shellfn.shell_function_at(old, "agy", lambda kind: _body(kind, []))
    assert wrong.is_file()
    assert shellfn.shell_function("agy", _body) == [str(good)]
    assert "function agy" in good.read_text("utf-8-sig") and shellfn.shell_function_in("agy") == [str(good)]
    # it held nothing but the function
    assert not wrong.exists()

    # the user's own lines stay, in both
    good.write_text("Set-Alias ll Get-ChildItem\n")
    wrong.write_text("mine\n")
    shellfn.shell_function_at(old, "agy", lambda kind: _body(kind, []))
    shellfn.shell_function("agy", _body)
    assert wrong.read_text() == "mine\n"
    shellfn.shell_function_at(old, "agy", lambda kind: _body(kind, []))
    shellfn.drop_shell_function("agy")
    assert good.read_text() == "Set-Alias ll Get-ChildItem\n" and wrong.read_text() == "mine\n"


def test_without_a_known_folder_it_is_the_homes_documents(windows, monkeypatch) -> None:
    here = str(windows["home"] / "Documents" / FIVE)
    monkeypatch.setattr(user_folders, "known_folder", lambda kind: ("", ""))
    assert shellfn.shell_function("agy", _body) == [here]
    # a home of OpenProgram's own keeps its own Documents
    monkeypatch.setattr(user_folders, "known_folder", lambda kind: (str(windows["docs"]), r"C:\Users\someone"))
    assert shellfn.shell_function("agy", _body) == [here]
    assert not (windows["docs"] / FIVE).exists()


def test_the_function_is_taken_out_once_the_policy_forbids_profiles(windows) -> None:
    windows["docs"] = windows["home"] / "Documents"
    profile = windows["docs"] / FIVE
    assert shellfn.shell_function("agy", _body) == [str(profile)]
    windows["policy"] = "Restricted"
    assert shellfn.shell_function_in("agy") == []
    shellfn.drop_shell_function("agy")
    # an empty one would still be an error in each terminal
    assert not profile.exists()


def test_codex_disconnected_under_restricted_leaves_nothing(homes, windows, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(codex_cli, "installed", lambda: True)
    profile = windows["docs"] / FIVE
    engine.connect("codex_cli", {"model": "openrouter/x"})
    assert "function codex" in profile.read_text("utf-8-sig") and engine.status("codex_cli")["startNotice"] == ""
    windows["policy"] = "Restricted"
    assert "in no shell profile" in engine.status("codex_cli")["startNotice"]
    engine.disconnect("codex_cli")
    assert not profile.exists()


def test_a_function_in_the_wrong_profile_moves_as_openprogram_starts(homes, windows, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(codex_cli, "installed", lambda: True)
    monkeypatch.setattr(agy, "shell", lambda on: shellfn.shell_function("agy", _body))
    good, wrong = windows["docs"] / FIVE, windows["home"] / "Documents" / FIVE
    windows["docs"] = windows["home"] / "Documents"
    engine.connect("codex_cli", {"model": "openrouter/x"})
    shellfn.shell_function("agy", _body)
    assert wrong.is_file()
    windows["docs"] = good.parents[1]
    real = engine.owned
    monkeypatch.setattr(engine, "owned", lambda agent: agent == "agy" or real(agent))
    lifecycle.rewire()
    assert not wrong.exists()
    assert shellfn.shell_function_in("codex") == [str(good)] == shellfn.shell_function_in("agy")
    # taken out by the user there: it stays out
    good.write_text("mine\n")
    lifecycle.rewire()
    assert good.read_text() == "mine\n"


def test_powershell_7s_profile_is_in_the_same_folder(windows) -> None:
    (windows["docs"] / "PowerShell").mkdir()
    windows["policy"] = "Restricted"
    assert shellfn.shell_function("agy", _body) == [str(windows["docs"] / SEVEN)]


def test_windows_powershell_is_named_where_only_powershell_7_has_the_function(homes, windows, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(codex_cli, "installed", lambda: True)
    which = shellfn.shutil.which
    monkeypatch.setattr(shellfn.shutil, "which", lambda name, *a, **k: "pwsh.exe" if name == "pwsh" else which(name, *a, **k))
    windows["policy"] = "Restricted"
    engine.connect("codex_cli", {"model": "openrouter/x"})
    assert shellfn.shell_function_in("codex") == [str(windows["docs"] / SEVEN)]
    said = engine.status("codex_cli")["startNotice"]
    assert "not in the profile of Windows PowerShell" in said and "PowerShell 7" not in said
    assert said.endswith("in Windows PowerShell run " + codex_cli.without_function())
    # Windows PowerShell may run one, and connecting again gives it the function
    windows["policy"] = "RemoteSigned"
    engine.connect("codex_cli", {"model": "openrouter/x"})
    assert engine.status("codex_cli")["startNotice"] == ""
    engine.disconnect("codex_cli")
