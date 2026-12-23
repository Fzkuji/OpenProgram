"""Antigravity CLI (agy) and the Antigravity app as magpie has them now, after
yetone/magpie's ``agy_pick_test.go`` (a custom model per level up to max),
``agy_through_app_test.go``, ``agy_posix_test.go`` (the function in a WSL
distro), ``antigravity_windows_app_test.go``, ``antigravity_own_models_test.go``,
``internal/gateway/agy_subagent_test.go`` and the PowerShell function of
commit ecbe0c036."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import types
from pathlib import Path

import pytest

from .test_agents_editors import REF, home, use  # noqa: F401 - fixtures


# A custom model per level, xhigh and max too (magpie 41eeffd05)

def test_agy_lists_a_custom_model_per_level_up_to_max() -> None:
    from openprogram.models.gateway.agents import agy
    text = agy.override_text("v/pro", [{"id": "v/pro", "thinking_levels": ["none", "high", "max"]},
                                       {"id": "f/u", "thinking_levels": ["low", "medium", "high", "xhigh", "max"]},
                                       {"id": "k/one", "thinking_levels": ["none", "high"]}])
    models = json.loads(text)["customModelsConfig"]["customModels"]
    assert models["openprogram/v/pro:max"] == {"apiProvider": agy.API_PROVIDER, "modelName": "v/pro",
                                               "thinkingLevel": "max"}
    assert "openprogram/v/pro:high" in models and "openprogram/v/pro:none" not in models
    assert "openprogram/v/pro:xhigh" not in models
    assert {f"openprogram/f/u:{level}" for level in agy.LEVEL_NAMES} <= set(models)
    # one level agy takes is no choice
    assert not any(key.startswith("openprogram/k/one:") for key in models)


# Its check (magpie agy Check)

def _agy(home: Path, monkeypatch) -> Path:
    from openprogram.models.gateway.agents import agy, antigravity, shellfn
    monkeypatch.setattr(shellfn, "shell_profiles", lambda: [shellfn.Profile("posix", home / ".zshrc", True)])
    use(monkeypatch, agy.agent(), antigravity.agent())
    folder = home / ".gemini" / "antigravity-cli"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "settings.json").write_text("{}")
    return folder


def test_agy_check_names_a_lost_custom_model_and_another_provider(home, monkeypatch) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import agy, engine
    folder = _agy(home, monkeypatch)
    assert agy.agent().check is not None and agy._check() == ""
    engine.connect("agy", {"model": REF})
    assert agy._check() == ""
    over = folder / "openprogram-settings.json"
    doc = json.loads(over.read_text())
    doc["modelProvider"] = "vertex"
    over.write_text(json.dumps(doc))
    assert "modelProvider (openprogram-settings.json) is vertex, not gemini" in agy._check()
    del doc["modelProvider"]
    over.write_text(json.dumps(doc))
    assert "is (default), not gemini" in agy._check()
    doc["modelProvider"] = "gemini"
    del doc["customModelsConfig"]["customModels"]["openprogram/" + REF]
    over.write_text(json.dumps(doc))
    assert agy._check() == (f"Antigravity CLI's custom model openprogram/{REF} (openprogram-settings.json) is gone, "
                            "so it no longer reaches OpenProgram")
    engine.disconnect("agy")
    assert agy._check() == ""


# PowerShell reads `openprogram agy env` through a pipeline (magpie ecbe0c036)

def test_powershell_functions_pipe_the_env_call() -> None:
    from openprogram.models.gateway.agents import agy, dim
    prog = ["C:\\Program Files\\op\\python.exe", "-I", "-m", "openprogram"]
    for text, sub in ((agy.function("powershell", prog), "agy"), (dim.function("powershell", prog), "dim")):
        assert "foreach ($l in" not in text
        assert (f"& 'C:\\Program Files\\op\\python.exe' '-I' '-m' 'openprogram' {sub} env --escaped | ForEach-Object "
                "{ $k, $v = \"$_\" -split '=', 2; if ($v) { $start[$k] = [uri]::UnescapeDataString($v) } }") in text


# A subagent model OpenProgram doesn't serve keeps the request and says why

def test_agy_subagent_pick_says_why_it_stays(monkeypatch) -> None:
    from openprogram.models.gateway import agy_subagent, conversion, stash
    values = {"model": REF, "subagent": "gone/model"}
    monkeypatch.setattr(stash, "entry", lambda agent: {"values": values} if agent == "agy" else None)
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [{"id": REF}])
    pick = agy_subagent.pick("gemini-4-argon")
    assert pick is not None and not pick.moved and pick.kept == agy_subagent.UNSERVED
    assert agy_subagent.move("gemini-4-argon") == "gemini-4-argon"
    values["subagent"] = REF
    assert agy_subagent.pick("gemini-4-argon") == agy_subagent.SubagentPick("gemini-4-argon", REF)
    assert agy_subagent.move("gemini-4-argon") == REF
    assert agy_subagent.pick(REF) is None and agy_subagent.pick("gemini-x") is not None
    del values["model"]
    assert agy_subagent.pick("gemini-4-argon") is None


# agy on OpenProgram through the Antigravity app (magpie aaf98f645)

def test_agy_follows_the_app_onto_openprogram(home, monkeypatch) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import agy, antigravity, engine
    _agy(home, monkeypatch)
    monkeypatch.setattr(antigravity, "app_version", lambda: "")
    admin = home / "admin_settings.json"
    monkeypatch.setattr(antigravity, "admin_path", lambda: admin)
    assert agy.through_app() == "" and agy.through_said() == ""

    engine.connect("antigravity", {"model": REF})
    assert agy.through_app() == "Antigravity"
    said = agy.through_said()
    assert "through the Antigravity app" in said and "only with Antigravity" in said
    status = engine.status("antigravity")
    assert "An agy not connected on its own row follows it too" in status["notice"]
    assert "leave its list too" in status["notice"]

    # an organisation's gateway, or the variable's, wins over the file
    admin.write_text(json.dumps({"gateway": {"url": "https://gateway.cymbal.com"}}))
    assert agy.through_app() == ""
    ours = json.loads((home / ".gemini" / "config" / "config.json").read_text())["gateway"]["url"]
    admin.write_text(json.dumps({"gateway": {"url": ours}}))
    assert agy.through_app() == "Antigravity"
    admin.unlink()
    monkeypatch.setenv("AGY_LLM_GATEWAY_URL", "https://gateway.cymbal.com")
    assert agy.through_app() == ""
    monkeypatch.setenv("AGY_LLM_GATEWAY_URL", ours)
    assert agy.through_app() == "Antigravity"
    monkeypatch.delenv("AGY_LLM_GATEWAY_URL")

    # connected on its own row, the row says so, not this
    engine.connect("agy", {"model": REF})
    assert agy.through_said() == ""
    engine.disconnect("agy")
    assert agy.through_said()

    # only ~/.antigravity/settings.json on OpenProgram: agy doesn't read it
    config = home / ".gemini" / "config" / "config.json"
    keep = config.read_text()
    config.write_text("{}")
    assert agy.through_app() == ""
    config.write_text(keep)
    engine.disconnect("antigravity")
    assert agy.through_app() == ""


# The Windows app, found by what its installer registered (magpie
# antigravity_windows_app_test.go; the registry itself is desktop_apps')

def test_antigravity_is_found_on_windows_by_its_registered_version(home, monkeypatch) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import antigravity, desktop_apps
    assert antigravity.APP.guid == "121a0be4-63bd-531e-acf8-fc3924c7e984"
    assert antigravity.APP.win == "antigravity/Antigravity.exe"
    folder = home / "Programs" / "antigravity"
    folder.mkdir(parents=True)
    version = {"v": "1.11.3"}
    monkeypatch.setattr(desktop_apps, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(desktop_apps, "windows_registered", lambda guid: (str(folder), version["v"])
                        if guid == antigravity.WINDOWS_GUID else ("", ""))
    # its program isn't in the folder registered: not it
    assert antigravity.app_version() == "" and not antigravity.detect()
    (folder / "Antigravity.exe").write_bytes(b"MZ")
    # one before 2.15, which takes no gateway, isn't it
    assert antigravity.app_version() == "1.11.3" and not antigravity.detect()
    version["v"] = "2.30.0"
    assert antigravity.app_version() == "2.30.0" and antigravity.detect()


# agy in a WSL distro (magpie agyDistroProfiles, agyDistroFunction)

def _place(tmp_path: Path, login: str = ""):
    from openprogram.models.gateway.agents.agy import Place
    root = tmp_path / "distro"
    distro_home = root / "home" / "me"
    distro_home.mkdir(parents=True)
    passwd = root / "etc" / "passwd"
    passwd.parent.mkdir(parents=True)
    lines = ["root:x:0:0:root:/root:/bin/bash"]
    if login:
        lines.append(f"me:x:1000:1000::/home/me:{login}")
    passwd.write_text("\n".join(lines) + "\n")
    return Place(distro_home, "/home/me", passwd)


def test_distro_profiles_follow_its_login_shell(tmp_path) -> None:
    from openprogram.models.gateway.agents.agy import Place, distro_login_shell, distro_profiles
    at = _place(tmp_path, "/usr/bin/zsh")
    assert distro_login_shell(at) == "zsh"
    kinds = [(p.kind, p.path.name, p.create) for p in distro_profiles(at)]
    assert kinds == [("posix", ".bashrc", False), ("posix", ".zshrc", True), ("fish", "config.fish", False)]
    (at.home / ".config" / "fish").mkdir(parents=True)
    assert distro_profiles(at)[2].create
    assert distro_login_shell(_place(tmp_path / "b")) == "bash"
    assert distro_login_shell(Place(at.home, "/home/me", None)) == "bash"
    assert at.native(at.home / ".zshrc") == "/home/me/.zshrc"


def test_distro_function_in_and_out(tmp_path) -> None:
    from openprogram.models.gateway.agents import agy
    at = _place(tmp_path, "/bin/bash")
    rc = at.home / ".bashrc"
    held = agy.distro_shell(at, True, "k1", "http://172.20.0.1:18100/gateway/gemini")
    assert held == [str(rc)]
    text = rc.read_text()
    assert "GOOGLE_GEMINI_BASE_URL='http://172.20.0.1:18100/gateway/gemini' command agy" in text
    assert agy.distro_check(at, "http://172.20.0.1:18100/gateway/gemini") == ""
    assert agy.distro_check(at, "http://172.20.0.9:18100/gateway/gemini") == (
        "Antigravity CLI's function agy in /home/me/.bashrc names OpenProgram at an address it no longer has")
    notice = agy.distro_notice(at, "k1", "http://gw", "openprogram/" + REF)
    assert "added it to /home/me/.bashrc" in notice
    assert "agy --settings '/home/me/.gemini/antigravity-cli/openprogram-settings.json'" in notice
    agy.distro_shell(at, False, "k1", "")
    assert rc.read_text() == ""


@pytest.mark.skipif(os.name == "nt", reason="POSIX shells")
def test_distro_function_runs_in_every_posix_shell(tmp_path) -> None:
    from openprogram.models.gateway.agents import agy
    shells = [found for name in ("dash", "sh", "bash", "zsh", "mksh") if (found := shutil.which(name))]
    if not shells:
        pytest.skip("no POSIX shell here")
    bin_dir, home_dir = tmp_path / "bin", tmp_path / "home"
    settings = home_dir / ".gemini" / "antigravity-cli" / "openprogram-settings.json"
    bin_dir.mkdir()
    settings.parent.mkdir(parents=True)
    stub = bin_dir / "agy"
    stub.write_text('#!/bin/sh\necho "agy key=$GEMINI_API_KEY gw=$GOOGLE_GEMINI_BASE_URL args=$*"\n')
    stub.chmod(0o755)
    profile = tmp_path / "distro.profile"
    profile.write_text("alias agy='echo ALIAS' 2>/dev/null\n# >>> openprogram agy >>>\n"
                       + agy.distro_function("posix", "k'1", "http://172.20.0.1:18100") + "\n# <<< openprogram agy <<<\n")
    env = {"HOME": str(home_dir), "PATH": f"{bin_dir}:/usr/bin:/bin"}

    def run(sh: str, *args: str) -> str:
        done = subprocess.run([sh, "-c", '. "$1" && shift && agy "$@"', "sh", str(profile), *args],
                              env=env, capture_output=True, text=True, timeout=30)
        return done.stdout.strip()

    for sh in shells:
        # off OpenProgram's models: as it is
        assert run(sh, "a", "b") == "agy key= gw= args=a b", sh
    settings.write_text('{\n  "modelProvider": "gemini",\n  "model": "openprogram/relay/glm-4.6"\n}\n')
    for sh in shells:
        assert run(sh, "a", "b") == (f"agy key=k'1 gw=http://172.20.0.1:18100 args=--settings {settings} "
                                     "--model openprogram/relay/glm-4.6 a b"), sh
        assert run(sh, "--model", "x") == f"agy key=k'1 gw=http://172.20.0.1:18100 args=--settings {settings} --model x", sh
        assert run(sh, "remote-control") == "agy key= gw= args=remote-control", sh


@pytest.mark.skipif(shutil.which("fish") is None, reason="no fish here")
def test_distro_function_runs_in_fish(tmp_path) -> None:
    from openprogram.models.gateway.agents import agy
    bin_dir, home_dir = tmp_path / "bin", tmp_path / "home"
    settings = home_dir / ".gemini" / "antigravity-cli" / "openprogram-settings.json"
    bin_dir.mkdir()
    settings.parent.mkdir(parents=True)
    settings.write_text('{"model": "openprogram/relay/glm-4.6"}\n')
    stub = bin_dir / "agy"
    stub.write_text('#!/bin/sh\necho "agy key=$GEMINI_API_KEY args=$*"\n')
    stub.chmod(0o755)
    script = tmp_path / "f.fish"
    script.write_text(agy.distro_function("fish", "k'1", "http://gw") + "\nagy a\n")
    done = subprocess.run([shutil.which("fish"), "--no-config", str(script)], capture_output=True, text=True,
                          env={"HOME": str(home_dir), "PATH": f"{bin_dir}:/usr/bin:/bin"}, timeout=30)
    assert done.stdout.strip() == f"agy key=k'1 args=--settings {settings} --model openprogram/relay/glm-4.6 a"
