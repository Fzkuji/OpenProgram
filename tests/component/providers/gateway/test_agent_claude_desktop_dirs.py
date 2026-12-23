"""Claude Desktop's folders on each system and Claude Code's detection beside
Cindy, after yetone/magpie ``internal/desktopdir/desktopdir_test.go``,
``claudedesktop_windows_test.go`` and ``cindy_test.go``. Windows is played
with a given platform, environment and folders under tmp_path."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from openprogram.models.gateway.agents import desktop_dirs


def _ran(folder: Path, when: float) -> None:
    """Desktop ran in ``folder`` at ``when``."""
    folder.mkdir(parents=True, exist_ok=True)
    state = folder / "Local State"
    state.write_text("{}")
    os.utime(state, (when, when))


def test_mac_and_linux_have_one_set(tmp_path) -> None:
    mac = desktop_dirs.sets("darwin", tmp_path)
    support = tmp_path / "Library" / "Application Support"
    assert mac == [desktop_dirs.Dirs(support / "Claude", support / "Claude", support / "Claude-3p")]
    assert desktop_dirs.isolated("darwin", tmp_path) == support / "Claude-OpenProgram-3p"
    linux = desktop_dirs.sets("linux", tmp_path, {"XDG_CONFIG_HOME": str(tmp_path / "xdg")})
    assert linux[0].three_p == tmp_path / "xdg" / "Claude-3p"
    assert desktop_dirs.sets("linux", tmp_path, {"XDG_CONFIG_HOME": "relative"})[0].data == tmp_path / ".config" / "Claude"
    assert desktop_dirs.isolated("linux", tmp_path) is None and desktop_dirs.isolated("win32", tmp_path) is None


def test_windows_classic_and_packaged_sets(tmp_path) -> None:
    env = {"APPDATA": str(tmp_path / "Roaming"), "LOCALAPPDATA": str(tmp_path / "Local")}
    local = tmp_path / "Local"
    (local).mkdir()
    classic = desktop_dirs.sets("win32", tmp_path, env)
    assert classic == [desktop_dirs.Dirs(tmp_path / "Roaming" / "Claude", local / "Claude", local / "Claude-3p")]
    # a folder named Claude… found as CC Switch finds it
    (local / "Claude-3p-beta").mkdir()
    assert desktop_dirs.sets("win32", tmp_path, env)[0].three_p == local / "Claude-3p-beta"
    (local / "Claude-3p-beta").rmdir()

    pkg = local / "Packages" / "Claude_pzs8sxrjxfjjc" / "LocalCache"
    pkg.mkdir(parents=True)
    both = desktop_dirs.sets("win32", tmp_path, env)
    assert both[0].package == pkg and both[0].three_p == pkg / "Local" / "Claude-3p"
    assert both[1].package is None  # neither ran yet: the package's first
    now = time.time()
    _ran(tmp_path / "Roaming" / "Claude", now)
    assert desktop_dirs.sets("win32", tmp_path, env)[0].package is None  # the usual folders ran
    _ran(pkg / "Local" / "Claude-3p", now + 60)
    assert desktop_dirs.sets("win32", tmp_path, env)[0].package == pkg  # the package's ran last
    assert desktop_dirs.find("win32", tmp_path, env).package == pkg


def test_the_stores_package_folder_is_found(tmp_path) -> None:
    local = tmp_path / "Local"
    store = local / "Packages" / "AnthropicPBC.Claude_abc" / "LocalCache"
    store.mkdir(parents=True)
    assert desktop_dirs.package_dir(local) == store
    other = local / "Packages" / "Claude_xyz" / "LocalCache"
    other.mkdir(parents=True)
    _ran(store / "Roaming" / "Claude", time.time())
    assert desktop_dirs.package_dir(local) == store  # the one Desktop ran in


def test_desktop_installed_on_windows(tmp_path) -> None:
    env = {"LOCALAPPDATA": str(tmp_path / "Local")}
    none = lambda: []  # noqa: E731
    assert not desktop_dirs.installed("win32", tmp_path, env, none)
    assert not desktop_dirs.installed("darwin", tmp_path, env, none)
    # %APPDATA%\Claude alone is what an uninstall leaves behind
    (tmp_path / "AppData" / "Roaming" / "Claude").mkdir(parents=True)
    assert not desktop_dirs.installed("win32", tmp_path, env, none)
    assert desktop_dirs.installed("win32", tmp_path, env,
                                  lambda: ["Claude_1.0.0.0_x64__pzs8sxrjxfjjc"])
    assert desktop_dirs.installed("win32", tmp_path, env,
                                  lambda: ["AnthropicPBC.Claude_1.0.0.0_neutral__abc"])
    # a resource package, or another app's, is not it
    assert not desktop_dirs.installed("win32", tmp_path, env,
                                      lambda: ["Claude_1.0.0.0_neutral_split.scale-100_pzs8sxrjxfjjc",
                                               "ClaudeHelper_1.0.0.0_x64__abc"])
    squirrel = tmp_path / "Local" / "AnthropicClaude" / "claude.exe"
    squirrel.parent.mkdir(parents=True)
    squirrel.write_text("")
    assert desktop_dirs.installed("win32", tmp_path, env, none)


def test_desktop_on_windows_is_wired_into_both_sets(tmp_path, monkeypatch) -> None:
    """A packaged Desktop gets every file twice; the set it last ran in decides the check."""
    import json

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url",
                        lambda stable=False: "http://127.0.0.1:18100")
    monkeypatch.setattr("openprogram.models.gateway.conversion.enabled_model_refs",
                        lambda: [{"id": "deepseek/deepseek-chat", "name": "DeepSeek Chat", "provider": "deepseek",
                                  "context_window": 128000, "thinking_levels": []}])
    monkeypatch.setattr("openprogram.models.gateway.agents.base.app_bundles", lambda app: [])
    monkeypatch.setattr(desktop_dirs, "store_packages", lambda: [])
    (tmp_path / "home").mkdir()
    pkg = tmp_path / "Local" / "Packages" / "Claude_pzs8sxrjxfjjc" / "LocalCache"
    pkg.mkdir(parents=True)
    from types import SimpleNamespace

    from openprogram.models.gateway.agents import claude_desktop as cd
    from openprogram.models.gateway.agents import engine
    windows = SimpleNamespace(platform="win32")
    monkeypatch.setattr(desktop_dirs, "sys", windows)
    monkeypatch.setattr(cd, "sys", windows)
    sets = cd.usual_sets()
    assert [p.key for p in sets] == [cd.PACKAGE_KEY, ""]
    assert cd.agent().installed()  # the package folder
    engine.connect("claude_desktop", {"model": "deepseek/deepseek-chat"})
    for p in sets:
        assert json.loads(p.prof.read_text())["inferenceProvider"] == "gateway"
        assert json.loads(p.config.read_text()) == {"deploymentMode": "3p"}
    assert sets[0].prof.is_relative_to(pkg) and not sets[1].prof.is_relative_to(pkg)
    assert cd._check() == ""
    # Desktop ran in the usual folders last: their mode decides
    _ran(sets[1].dir3p, time.time())
    prof = json.loads(sets[0].prof.read_text())
    prof["disableDeploymentModeChooser"] = False
    sets[0].prof.write_text(json.dumps(prof))
    sets[0].config3p.write_text('{"deploymentMode":"1p"}')
    assert cd._check() == ""
    sets[1].prof.write_text(json.dumps(prof))
    sets[1].config3p.write_text('{"deploymentMode":"1p"}')
    assert "is 1p now" in cd._check() and str(sets[1].dir3p) in cd._check()
    engine.disconnect("claude_desktop")
    assert not any(p.prof.exists() for p in sets)


# Claude Code beside Cindy (magpie claudeOnlyCindys)

@pytest.fixture
def cindy_home(tmp_path, monkeypatch):
    from openprogram.models.gateway.agents import claude_code, cindy
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData" / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    copy = tmp_path / "cindy" / "claude-code" / "2.1.0" / ("claude.exe" if os.name == "nt" else "claude")
    copy.parent.mkdir(parents=True)
    copy.write_text("")
    monkeypatch.setattr(cindy, "dirs", lambda: [tmp_path / "cindy"])
    monkeypatch.setattr(claude_code, "find_tool", lambda name: None)
    monkeypatch.setattr("openprogram.models.gateway.agents.base.find_tool", lambda name: "")
    monkeypatch.setattr(claude_code, "_desktop_here", lambda user_home: False)
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text("{}")
    return tmp_path


def test_claude_code_is_not_installed_for_cindys_copy_alone(cindy_home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import claude_code
    agent = claude_code.agent()
    assert claude_code.only_cindys() and not agent.installed()
    # the user's own Claude Code beside it
    monkeypatch.setattr(claude_code, "find_tool", lambda name: "/usr/local/bin/claude")
    monkeypatch.setattr("openprogram.models.gateway.agents.base.find_tool", lambda name: "/usr/local/bin/claude")
    assert not claude_code.only_cindys() and agent.installed()


@pytest.mark.parametrize("sign", ["local", "extension", "zed", "jetbrains"])
def test_anything_else_that_is_claude_code_makes_it_installed(cindy_home, sign) -> None:
    from openprogram.models.gateway.agents import claude_code
    if sign == "local":
        local = cindy_home / ".claude" / "local" / ("claude.exe" if os.name == "nt" else "claude")
        local.parent.mkdir(parents=True)
        local.write_text("")
    elif sign == "extension":
        (cindy_home / ".vscode" / "extensions" / "anthropic.claude-code-2.1.0").mkdir(parents=True)
    else:
        # where each editor keeps its files on this system
        support = cindy_home / "Library" / "Application Support"
        folders = {"darwin": {"zed": support / "Zed", "jetbrains": support / "JetBrains"},
                   "win32": {"zed": cindy_home / "AppData" / "Local" / "Zed",
                             "jetbrains": cindy_home / "AppData" / "Roaming" / "JetBrains"}}
        folder = folders.get(claude_code.sys.platform, {"zed": cindy_home / ".local" / "share" / "zed",
                                                        "jetbrains": cindy_home / ".config" / "JetBrains"})[sign]
        (folder / "external_agents" if sign == "zed" else folder).mkdir(parents=True)
    assert not claude_code.only_cindys() and claude_code.agent().installed()


def test_windows_paths_reads_mcp_from_data_dir_not_mode_dir(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from openprogram.models.gateway.agents import claude_desktop as cd

    monkeypatch.setattr(desktop_dirs, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    paths = cd.Paths()
    assert paths.dir == tmp_path / "Local" / "Claude"
    assert paths.mcp_from == tmp_path / "Roaming" / "Claude" / "claude_desktop_config.json"
