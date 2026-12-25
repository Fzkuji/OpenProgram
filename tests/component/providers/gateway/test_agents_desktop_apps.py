"""An agent's desktop app found on macOS, Windows and Linux, and its version
(magpie ``desktopapp_test.go``, ``gone_test.go``)."""
from __future__ import annotations

import plistlib
import sys
from pathlib import Path

import pytest

from openprogram.models.gateway.agents import base, desktop_apps
from openprogram.models.gateway.agents.base import Agent, App


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    (tmp_path / "home").mkdir()
    for cache in (desktop_apps._subs, desktop_apps._plists, desktop_apps._entries, desktop_apps._resolved):
        cache.clear()
    monkeypatch.setattr(desktop_apps, "RACY", -1.0)
    monkeypatch.setattr(desktop_apps, "store_packages", lambda: [])
    monkeypatch.setattr(desktop_apps, "windows_registered", lambda guid: ("", ""))
    yield


def _bundle(folder: Path, name: str, bundle_id: str, version: str = "1.2.3", binary: bool = False) -> Path:
    bundle = folder / name
    (bundle / "Contents" / "MacOS").mkdir(parents=True)
    info = {"CFBundleIdentifier": bundle_id, "CFBundleExecutable": name[:-4], "CFBundleShortVersionString": version}
    with open(bundle / "Contents" / "Info.plist", "wb") as handle:
        plistlib.dump(info, handle, fmt=plistlib.FMT_BINARY if binary else plistlib.FMT_XML)
    return bundle


def _agent(agent_id: str = "dsh", bin: str = "dsh", folder: Path | None = None) -> Agent:
    where = folder or Path.home() / ".dsh"
    return Agent(id=agent_id, name=agent_id, icon="", path=lambda: where / "config.json", wire=lambda at: [],
                 bin=bin, dir=lambda: where)


# macOS

def test_mac_bundle_one_folder_down_and_through_spotlight(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    apps = tmp_path / "Applications"
    (apps / "AI").mkdir(parents=True)
    (apps / "Other.app").mkdir()  # a bundle is no folder to look in
    monkeypatch.setattr(desktop_apps, "app_folders", lambda: [apps, tmp_path / "home" / "Applications"])
    app = App("com.deepseek.dsh.test", ("DeepSeek Harness.app",))
    assert base.app_bundles(app) == []
    found = _bundle(apps / "AI", "DeepSeek Harness.app", "com.deepseek.dsh.test", "0.2.2")
    desktop_apps._subs.clear()
    assert base.app_bundles(app) == [found]
    assert desktop_apps.version(app) == "0.2.2"
    # a bundle of another id under the name is not the app
    other = App("com.other", ("DeepSeek Harness.app",))
    assert base.app_bundles(other) == []

    # Spotlight: a bundle anywhere, the Trash aside, asked once for every known id
    far = _bundle(tmp_path / "elsewhere", "Far.app", "com.far.test", "9.0", binary=True)
    asked: list[list[str]] = []

    def ask(ids):
        asked.append(ids)
        return desktop_apps.spotlight_parse(
            f"{far}   kMDItemCFBundleIdentifier = com.far.test\n"
            f"/Users/u/.Trash/Far.app   kMDItemCFBundleIdentifier = com.far.test\n", ids)
    monkeypatch.setattr(desktop_apps, "SPOTLIGHT_IN_TESTS", True)
    monkeypatch.setattr(desktop_apps, "spotlight_ask", ask)
    monkeypatch.setattr(desktop_apps, "_spotlight", {"m": None, "at": 0.0, "asking": False, "settled": None})
    far_app = App("com.far.test", ("Far.app",))
    assert base.app_bundles(far_app) == [far]
    assert desktop_apps.version(far_app) == "9.0"
    assert base.app_bundles(far_app) == [far]
    assert len(asked) == 1 and "com.far.test" in asked[0] and "com.deepseek.dsh.test" in asked[0]
    assert not base.mac_app_removed(far_app)


def test_spotlight_parse_leaves_the_trash() -> None:
    out = ("/Applications/ChatGPT.app   kMDItemCFBundleIdentifier = com.openai.codex\n"
           "/Volumes/X/.Trashes/501/ChatGPT.app   kMDItemCFBundleIdentifier = com.openai.codex\n"
           "/Applications/Kun.app   kMDItemCFBundleIdentifier = com.xingyuzhong.deepseekgui\n"
           "garbage\n")
    found = desktop_apps.spotlight_parse(out, ["com.openai.codex", "com.x"])
    assert found == {"com.openai.codex": ["/Applications/ChatGPT.app"], "com.x": []}


def test_an_agent_with_its_desktop_app_is_no_leftover(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    apps = tmp_path / "Applications"
    apps.mkdir()
    monkeypatch.setattr(desktop_apps, "app_folders", lambda: [apps])
    monkeypatch.setattr(base, "find_tool", lambda name: "")
    from openprogram.models.gateway.agents import mu
    agent = mu.agent()
    (Path.home() / ".mu" / "agent").mkdir(parents=True)
    (Path.home() / ".mu" / "agent" / "settings.json").write_text("{}")
    assert agent.installed() and agent.cli_gone()
    _bundle(apps, "mu.app", "io.github.qybaihe.mu", "0.3.9")
    assert not agent.cli_gone() and agent.has_app()
    assert desktop_apps.app_version(agent) == "0.3.9"
    # only the app: still mu, here
    import shutil
    shutil.rmtree(Path.home() / ".mu")
    assert agent.installed()


# Windows

def test_windows_programs_folder_registry_and_store(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    local = tmp_path / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    app = App("com.deepseek.dsh", ("DeepSeek Harness.app",), win="DeepSeek Harness/DeepSeek Harness.exe",
              guid="1bf39983-50d0-5fe0-9ef4-cece76f67c5e")
    assert not desktop_apps.installed(app)
    exe = local / "Programs" / "DeepSeek Harness" / "DeepSeek Harness.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    assert desktop_apps.installed(app) and desktop_apps.version(app) == ""
    exe.unlink()
    # installed to a folder of the user's: found by its installer's record
    chosen = tmp_path / "D" / "tools" / "dsh"
    chosen.mkdir(parents=True)
    monkeypatch.setattr(desktop_apps, "windows_registered",
                        lambda guid: (str(chosen), " 0.2.2 ") if guid == app.guid else ("", ""))
    assert not desktop_apps.installed(app)  # its folder holds no program
    (chosen / "DeepSeek Harness.exe").write_text("")
    assert desktop_apps.installed(app) and desktop_apps.version(app) == "0.2.2"

    codex = App("com.openai.codex", ("ChatGPT.app",), store="OpenAI.Codex", publisher="2p2nqsd0c76g0")
    monkeypatch.setattr(desktop_apps, "store_packages", lambda: [
        "OpenAI.Codex_26.1.2.0_x64__2p2nqsd0c76g0",
        "OpenAI.Codex_26.9.0.0_neutral_split.scale-125_2p2nqsd0c76g0",
        "OpenAI.Codex_26.3.0.0_x64__2p2nqsd0c76g0",
        "Other.Codex_99.0.0.0_x64__2p2nqsd0c76g0",
    ])
    assert desktop_apps.installed(codex) and desktop_apps.version(codex) == "26.3.0.0"


def test_registered_in_reads_every_place_an_installer_writes() -> None:
    guid = "g"
    uninstall = "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\g"

    def reader(values):
        return lambda hive, key, name: values.get((hive, key, name), "")
    assert desktop_apps.registered_in(guid, reader({("HKCU", "Software\\g", "InstallLocation"): "C:\\a",
                                                    ("HKCU", uninstall, "DisplayVersion"): "1.0"})) == ("C:\\a", "1.0")
    assert desktop_apps.registered_in(guid, reader({("HKLM", uninstall, "DisplayIcon"): "D:\\tools\\dsh\\DeepSeek Harness.exe,0",
                                                    ("HKLM", uninstall, "DisplayVersion"): "2.0"})) == ("D:\\tools\\dsh", "2.0")
    assert desktop_apps.registered_in(guid, reader({("HKCU", uninstall, "UninstallString"):
                                                    '"C:\\P\\X\\Uninstall X.exe" /currentuser'})) == ("C:\\P\\X", "")
    assert desktop_apps.registered_in(guid, reader({})) == ("", "")
    assert desktop_apps.registered_exe_dir("nothing here") == ""
    assert desktop_apps.registered_exe_dir("X.exe") == ""


def test_store_app_version_takes_the_main_package_only() -> None:
    packages = ["A_1.2.3.4_x64__p", "A_1.10.0.0_x64__p", "A_9.0.0.0_neutral_split.scale-100_p", "A_bad_x64__p"]
    assert desktop_apps.store_app_version(packages, "A", "p") == "1.10.0.0"
    assert desktop_apps.store_app_version(packages, "A", "q") == ""


def test_on_windows_a_desktop_apps_folder_is_never_a_leftover(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(base, "find_tool", lambda name: "")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    (Path.home() / ".dsh").mkdir()
    (Path.home() / ".dsh" / "config.json").write_text("{}")
    assert not _agent("dsh").cli_gone()
    hermes = _agent("hermes", "hermes", Path.home() / ".dsh")
    assert hermes.cli_gone()


# Linux

@pytest.mark.skipif(sys.platform == "win32", reason="the folders and the execute bit of Linux programs")
def test_linux_packages_and_appimage_entries(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    root = tmp_path / "root"
    monkeypatch.setattr(desktop_apps, "SYSTEM_ROOT", str(root))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_DATA_DIRS", "/usr/share")
    app = App("com.deepseek.dsh", ("DeepSeek Harness.app",), linux_dirs=("/usr/lib/deepseek-harness-desktop",
              "/opt/DeepSeek Harness"), linux_exe="deepseek-harness", linux_name="DeepSeek Harness", linux_scheme="dsh")
    assert not desktop_apps.installed(app)
    folder = root / "opt" / "DeepSeek Harness"
    (folder / "resources").mkdir(parents=True)
    (folder / "deepseek-harness").write_text("")
    assert not desktop_apps.installed(app)  # no Electron app beside it
    (folder / "resources" / "app.asar").write_text("")
    assert desktop_apps.installed(app)

    # an AppImage registered by a desktop entry of the user's
    import shutil
    shutil.rmtree(folder)
    image = tmp_path / "Apps" / "DeepSeek-Harness.AppImage"
    image.parent.mkdir()
    image.write_text("")
    image.chmod(0o755)
    entries = tmp_path / "data" / "applications"
    entries.mkdir(parents=True)
    entry = entries / "appimagekit-dsh.desktop"
    entry.write_text("[Desktop Entry]\nType=Application\nName=DeepSeek Harness\n"
                     f"Exec=env DESKTOPINTEGRATION=1 \"{image}\" %U\nMimeType=x-scheme-handler/dsh;\n")
    desktop_apps._entries.clear()
    assert desktop_apps.installed(app)
    # a hidden one, another app's, or one whose program is gone is none
    entry.write_text(entry.read_text().replace("Type=Application\n", "Type=Application\nHidden=true\n"))
    desktop_apps._entries.clear()
    assert not desktop_apps.installed(app)
    assert desktop_apps.app_entry_program("[Desktop Entry]\nName=Other\nExec=x\nMimeType=x-scheme-handler/dsh;",
                                          "DeepSeek Harness", "dsh") == ""
    assert desktop_apps.app_entry_program("[Desktop Entry]\nName=DeepSeek Harness\nExec=/opt/x/y %U\n"
                                          "MimeType=text/plain;x-scheme-handler/dsh;", "DeepSeek Harness", "dsh") == "/opt/x/y"

    # the vendor's own package: its folder and version
    codex = App("com.openai.codex", ("ChatGPT.app",), linux="/usr/lib/chatgpt")
    meta = root / "usr" / "lib" / "chatgpt" / "resources" / "linux-package-metadata.json"
    meta.parent.mkdir(parents=True)
    meta.write_text('{"codexAppBrand":"chatgpt","codexBuildFlavor":"prod","version":"26.1027.30824"}')
    assert desktop_apps.installed(codex) and desktop_apps.version(codex) == "26.1027.30824"


def test_every_desktop_app_of_magpies_table_is_declared() -> None:
    windows = {"dsh": "DeepSeek Harness/DeepSeek Harness.exe", "ds_bot": "DS Bot/DS Bot.exe", "mu": "mu/mu.exe",
               "craft-agents": "@craft-agentelectron/Craft Agents.exe", "kun": "Kun/Kun.exe",
               "penguin": "PenguinHarness/PenguinHarness.exe", "antigravity": "antigravity/Antigravity.exe",
               "minimax_code": "MiniMax Code/MiniMax Code.exe", "vibe": "le-chat-desktop/Vibe.exe"}
    for agent_id in desktop_apps.DESKTOP:
        assert desktop_apps.apps_of(agent_id), agent_id
    for agent_id, exe in windows.items():
        assert desktop_apps.apps_of(agent_id)[0].win == exe, agent_id
    assert desktop_apps.apps_of("codex")[0].store == "OpenAI.Codex"
    assert [a.bundle_id for a in desktop_apps.apps_of("dsh")] == [
        "com.deepseek.dsh", "ai.deepseek.dsh.desktop.next", "ai.deepseek.dsh.desktop"]
    assert desktop_apps.apps_of("dsh")[0].linux_scheme == "dsh"
    assert desktop_apps.apps_of("claude_code") == ()
    from openprogram.models.gateway.agents import all_agents
    ids = {agent.id for agent in all_agents()}
    assert set(desktop_apps.DESKTOP) <= ids
