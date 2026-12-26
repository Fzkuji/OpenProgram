"""Claude Desktop in its third-party ("3p") gateway mode.

After yetone/magpie ``internal/agent/claudedesktop.go``,
``claudedesktop_gateway.go``, ``claudedesktop_models.go``,
``claudedesktop_isolated.go``, ``internal/desktopiso``,
``internal/library/desktop_managed.go`` and the Desktop parts of
``claude.go`` (MIT License, Copyright (c) yetone). Desktop runs on a
third-party gateway in its 3p deployment mode, Anthropic's own deployment for
an inference gateway: no Anthropic sign-in, its Code and Cowork tabs on the
gateway's models. The mode is ``deploymentMode`` in
``claude_desktop_config.json``, in Desktop's own folder and in ``Claude-3p``
beside it; the gateway is a profile in ``Claude-3p/configLibrary``, the one
``_meta.json`` applies::

    Claude/claude_desktop_config.json      {"deploymentMode":"3p",…}
    Claude-3p/claude_desktop_config.json   {"deploymentMode":"3p",…}
    Claude-3p/configLibrary/<id>.json      {"inferenceProvider":"gateway",
      "inferenceGatewayBaseUrl":"http://127.0.0.1:<port>/gateway/anthropic",
      "inferenceGatewayApiKey":"<this agent's own gateway key>",
      "inferenceGatewayAuthScheme":"bearer",
      "coworkEgressAllowedHosts":["*"],"claudeAiImport":{…},
      "toolSearchEnabled":true,"modelPrefer1mContext":true}
    Claude-3p/configLibrary/_meta.json     {"appliedId":"<id>",
      "entries":[…,{"id":"<id>","name":"OpenProgram"}]}

The folders are found by ``desktop_dirs``: a packaged (MSIX) Desktop on
Windows gets all of it twice, in the package's folders and the real ones,
and the set Desktop last ran in decides the check. Desktop reads all this at
start-up only. The policies after the key are seeded once: a value the user
sets in Desktop's window, or takes away, stays theirs, through turning it off
and on again too. The MCP servers and language of Desktop's signed-in profile
are carried into Claude-3p, its userData in 3p mode, and every sync gives a
connected Desktop the policies, the model list and a key the gateway takes.
The remote MCP servers set up in OpenProgram go into the profile's
``managedMcpServers`` beside the user's own entries, on connect, on every
sync and whenever OpenProgram's MCP servers change (``desktop_managed``);
disconnecting takes them out again.
With no ``inferenceModels`` Desktop lists the gateway's ``/v1/models``, which
the gateway gives it by ids it keeps (``gateway/desktop.py``); while a model
is picked for a tier the profile lists them, each pick with the Claude model
it behaves as.

The way back to the Anthropic sign-in stays open. OpenProgram's profile never
holds ``disableDeploymentModeChooser``, with which Desktop offers no Anthropic
sign-in, and a reconnect of OpenProgram's own (a moved port, a model that
left) leaves the mode or the profile the user went to in Desktop. The profile
in ``_meta.json`` counts as connected with or without a record here, and a
disconnect then always takes it out: no other profile is applied but the one
known to be the user's, and with none applied no ``deploymentMode`` "3p" stays,
so Desktop starts with its own sign-in.

Desktop's own sign-in is never read or passed on: the profile carries an
OpenProgram gateway key, and the gateway answers with OpenProgram's own
provider keys only.

The Code tab runs Claude Code on the user's ``~/.claude/settings.json`` with
every model Desktop lists, and Claude Code takes one window for all it
doesn't know: each listed model gets its own there
(``claude_code.compact_writes``, magpie ``desktopPlan``), the largest is
``CLAUDE_CODE_MAX_CONTEXT_TOKENS``, ``CLAUDE_CODE_MODEL_CAPABILITIES`` says
what Desktop's ids can do, and ``CLAUDE_CODE_DISABLE_EXPLORE_INHERIT_CAP``
keeps Claude Code's Explore on Desktop's model. Each is the user's once they
set it, and disconnecting takes OpenProgram's out again, whatever Claude Code
itself is connected to.

The isolated Desktop (Runs In) is a copy in a folder of its own, its Code tab
on a Claude Code folder of its own (``~/.claude-openprogram-desktop``) for a
copy made new. Its launcher shows Claude.app's icon with OpenProgram's badge
at the bottom right (``desktop_badge``).
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Optional

from openprogram.host._platform.language import tr
from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from .. import edit
from ..edit import ConfigText, ConfigUnreadable, get_path
from . import desktop_dirs, desktop_managed
from .base import Agent, App, Field, Wiring, Write

AGENT_ID = "claude_desktop"
#: OpenProgram's profile in Desktop's configLibrary: a UUID like the ones
#: Desktop makes, its last part "openpr" in hex.
PROFILE_ID = "00000000-0000-4000-8000-6f70656e7072"
PROFILE_NAME = "OpenProgram"
IMPORT_ON = {"enabled": True, "bannerBehavior": "detect"}
#: Policies written once each, where the profile has none (magpie
#: desktopSeedOnce): the user may tighten them in Desktop.
SEEDS = {
    "coworkEgressAllowedHosts": ["*"],    # Cowork's network egress, as magpie opens it
    "claudeAiImport": IMPORT_ON,          # Settings → Import of the signed-in sessions
    "toolSearchEnabled": True,            # MCP tools behind ToolSearch
    "modelPrefer1mContext": True,         # a 1M model by its 1M entry
}
#: Seeded once where the profile points beyond loopback, for SSH remote
#: sessions, which 3p mode allows no host for until it says so (magpie desktopSeedSSH).
SSH_SEED = ("sshHostAllowlist", ["*"])
#: The policy that hides Desktop's Anthropic sign-in: taken out of
#: OpenProgram's profile wherever it is true.
CHOOSER_OFF = "disableDeploymentModeChooser"
_LOCALE = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
APP = App("com.anthropic.claudefordesktop", ("Claude.app",),
          instance=lambda command: desktop_instance(command), reopen=lambda run: reopen_isolated(run))
#: Keys of the Claude Code settings the Code tab runs on that are the user's
#: once they set them: written, but no drift.
CODE_LOOSE = ("env.CLAUDE_CODE_MODEL_CAPABILITIES", "env.CLAUDE_CODE_DISABLE_EXPLORE_INHERIT_CAP",
              "env.CLAUDE_CODE_MAX_CONTEXT_TOKENS")

# The sets of Desktop's folders OpenProgram wires end their keys with these
# (magpie desktopPaths.key): "" for the usual ones.
PACKAGE_KEY = ".package"
ISOLATED_KEY = ".isolated"


class Paths:
    """The files OpenProgram writes for one set of Desktop's folders (magpie
    ``desktopPaths``): the usual set, ``dirs`` (a packaged Desktop's own on
    Windows), or with ``isolated`` the copy's, whose userData and 3p folder
    are one (magpie ``desktopIsolatedSet``), given the language and MCP
    servers of the user's own Desktop."""

    def __init__(self, isolated: bool = False, dirs: Optional[desktop_dirs.Dirs] = None) -> None:
        own = desktop_dirs.find()
        if isolated:
            folder = desktop_dirs.isolated() or own.three_p
            mode = three = folder
            data, self.key = own.data, ISOLATED_KEY
            mcp_from = own.data / "claude_desktop_config.json"
        else:
            found = dirs or own
            mode, three, data = found.mode, found.three_p, found.data
            self.key = PACKAGE_KEY if found.package is not None else ""
            mcp_from = data / "claude_desktop_config.json"
        self.isolated = isolated
        self.dir, self.dir3p = mode, three
        self.config = mode / "claude_desktop_config.json"
        self.config3p = three / "claude_desktop_config.json"
        self.library = three / "configLibrary"
        self.meta = self.library / "_meta.json"
        self.prof = self.library / f"{PROFILE_ID}.json"
        self.app = data / "config.json"
        self.app3p = three / "config.json"
        self.mcp_from = mcp_from


def usual_sets() -> list[Paths]:
    """Every set of Desktop's own folders, the one it reads first first
    (magpie ``desktopUsualSets``)."""
    return [Paths(dirs=found) for found in desktop_dirs.sets()]


def isolated_dir() -> Optional[Path]:
    """The isolated Desktop's folder, ``None`` where Desktop can't run so (only macOS)."""
    return desktop_dirs.isolated()


def _record_values() -> dict[str, Any]:
    from .. import stash
    try:
        record = stash.entry(AGENT_ID) or {}
    except stash.StashUnreadable:
        return {}
    return dict(record.get("values") or {})


def isolated_on(values: Optional[dict[str, Any]] = None) -> bool:
    values = _record_values() if values is None else values
    return values.get("runs_in") == "isolated" and isolated_dir() is not None


def current_sets(values: Optional[dict[str, Any]] = None) -> list[Paths]:
    """The sets OpenProgram wires (magpie ``desktopSets``): the copy's alone
    while it is on, else every usual one."""
    return [Paths(True)] if isolated_on(values) else usual_sets()


def current_paths() -> Paths:
    """The first set of the Desktop OpenProgram is connected to now."""
    return current_sets()[0]


# The isolated Desktop (magpie claudedesktop_isolated.go and
# internal/desktopiso): on a Mac, Desktop's 3p mode runs in a folder of its
# own, ~/Library/Application Support/Claude-OpenProgram-3p, started by
# ~/Applications/Claude OpenProgram.app, whose executable is a script that
# runs the user's Claude.app with --user-data-dir set to that folder.
# Desktop's 3p folder is its userData with "-3p" added unless it ends so
# already, so the folder holds the whole 3p mode, and the user's own Desktop,
# signed in with Anthropic, runs beside it untouched. Off by default: the
# "Runs In" field turns it on; changed while Desktop is on the gateway, the
# wiring moves between the user's own Desktop and the copy in one step.
# Turning it off takes the app away and leaves the folder, with the chats in
# it.

ISOLATED_NAME = desktop_dirs.ISOLATED_NAME
LAUNCHER_NAME = "Claude OpenProgram"
#: Its CFBundleIdentifier, which says a bundle by that name is OpenProgram's:
#: one without it is the user's and is never written over.
LAUNCHER_ID = "org.openprogram.claude-desktop"
LAUNCHER_EXE = "claude-openprogram"
#: The ``runs_in`` field's choice; ``""`` is Desktop's own folders.
RUNS_IN = [("isolated", f"{LAUNCHER_NAME}, a copy of its own")]

# The copy's Code tab runs Claude Code, on a folder of its own unless the user
# keeps it on ~/.claude (magpie desktopIsolatedClaudeDir, #6459): the
# launcher starts Desktop with CLAUDE_CONFIG_DIR set to it, which Desktop
# hands its sessions when its own Settings set none, and the windows and
# capabilities of Desktop's models go there instead of ~/.claude. A copy
# made new gets it; one made before keeps the ~/.claude its Code tab had,
# and a choice the user made either way stays theirs.

CODE_DIR_NAME = ".claude-openprogram-desktop"
OWN_CODE, SHARED_CODE = "own", "shared"
CODE_FOLDERS = [(OWN_CODE, "Its own Claude Code folder"), (SHARED_CODE, "~/.claude, as Claude Code's")]


def isolated_claude_dir() -> Path:
    """The copy's Claude Code folder, beside ~/.claude: a Claude Code row of
    its own once it holds a settings.json."""
    return Path.home() / CODE_DIR_NAME


def _iso_path() -> Path:
    from ..keys import gateway_dir
    return gateway_dir() / "claude-desktop-isolated.json"


def _iso_state() -> dict[str, Any]:
    try:
        doc = json.loads(_iso_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _iso_save(**fields: Any) -> None:
    state = {**_iso_state(), **fields}
    edit.write_atomic(_iso_path(), json.dumps(state, indent=2) + "\n")


def isolated_claude_on(values: Optional[dict[str, Any]] = None) -> bool:
    """The copy's Code tab has a Claude Code folder of its own: the user's
    pick, else what was decided for the copy when it was made."""
    values = _record_values() if values is None else values
    pick = values.get("code_folder") or ""
    if pick in (OWN_CODE, SHARED_CODE):
        return pick == OWN_CODE
    return bool(_iso_state().get("claude"))


def _code_folder_default(at: Wiring) -> None:
    """Keep the user's pick, else give a copy made new a Claude Code folder of
    its own (magpie ``desktopIsoClaudeDefault``): made new is the copy off and
    no Claude-OpenProgram-3p yet."""
    pick = at.values.get("code_folder") or ""
    state = _iso_state()
    if pick in (OWN_CODE, SHARED_CODE):
        if state.get("claude") != (pick == OWN_CODE) or not state.get("chosen"):
            _iso_save(claude=pick == OWN_CODE, chosen=True)
        return
    was = (at.previous.get("values") or {}) if at.previous else {}
    folder = isolated_dir()
    if was.get("runs_in") == "isolated" or (folder is not None and folder.is_dir()) \
            or state.get("claude") or state.get("chosen"):
        return
    _iso_save(claude=True, chosen=False)


def _make_code_dir() -> None:
    """The copy's Claude Code folder with an empty settings.json, which makes
    it a Claude Code's folder and gives OpenProgram the file to write; one
    there already is left as it is (magpie ``desktopIsoClaudeMake``)."""
    folder = isolated_claude_dir()
    folder.mkdir(mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
    settings = folder / "settings.json"
    if not settings.exists() and not settings.is_symlink():
        settings.write_text("{}\n", encoding="utf-8")
        os.chmod(settings, 0o600)


def code_dir(values: Optional[dict[str, Any]] = None) -> Optional[Path]:
    """The Claude Code folder Desktop's Code tab runs on when it isn't the
    usual one: the copy's own while both it and its folder are on (magpie
    ``desktopCodeDir``)."""
    values = _record_values() if values is None else values
    if not isolated_on(values) or not isolated_claude_on(values):
        return None
    return isolated_claude_dir()


def code_settings(values: Optional[dict[str, Any]] = None) -> Path:
    """The settings.json of the Claude Code Desktop's Code tab runs on."""
    from . import claude_code
    folder = code_dir(values)
    return folder / "settings.json" if folder is not None else claude_code.config_path()


def twin_code(agent_id: str) -> bool:
    """``agent_id`` is the Claude Code row of the copy's Code tab folder while
    the copy is on the gateway (magpie ``DesktopTwinCode``): its requests go
    to OpenProgram through the copy's own gateway whatever its settings.json
    says, so it isn't "not connected"."""
    from . import claude_code
    folder = code_dir()
    if folder is None or agent_id != f"claude_code#{claude_code.dir_name(folder.name)}":
        return False
    return wired(Paths(True))


def launcher_path() -> Path:
    return Path.home() / "Applications" / f"{LAUNCHER_NAME}.app"


def launcher_mine(bundle: Path) -> bool:
    try:
        info = (bundle / "Contents" / "Info.plist").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return f"<string>{LAUNCHER_ID}</string>" in info


def claude_app() -> Optional[Path]:
    """The user's Claude.app, ``None`` when none is installed."""
    from .base import app_bundles
    bundles = app_bundles(APP)
    return bundles[0] if bundles else None


def _plist_string(path: Path, key: str) -> str:
    import plistlib
    try:
        with open(path, "rb") as handle:
            value = plistlib.load(handle).get(key)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return ""
    return value.strip() if isinstance(value, str) else ""


def launcher_script(app: Path, exe: str, folder: Path, claude_dir: Optional[Path] = None) -> str:
    """The launcher's executable (magpie ``desktopiso.Script``): Desktop's own
    executable ``exe`` in ``app`` (else in /Applications or ~/Applications,
    where it may have moved since) run on ``folder``, its Code tab's Claude
    Code on ``claude_dir`` when one is given. A Desktop already running on
    that folder is not started a second time: two copies on one userData
    share no lock."""
    def q(value: str) -> str:
        return "'" + value.replace("'", "'\\''") + "'"
    env = f"export CLAUDE_CONFIG_DIR={q(str(claude_dir))}\n" if claude_dir is not None else ""
    return ("#!/bin/sh\n"
            "# Claude Desktop on OpenProgram, in a folder of its own; made by OpenProgram.\n"
            "# Turning Runs In back off in OpenProgram takes it away again.\n"
            f"dir={q(str(folder))}\n"
            f"{env}"
            f"exe={q(exe)}\n"
            "if /usr/bin/pgrep -f -- \"--user-data-dir=$dir( |\\$)\" >/dev/null 2>&1; then exit 0; fi\n"
            f"for app in {q(str(app))} /Applications/Claude.app \"$HOME/Applications/Claude.app\"; do\n"
            "\tif [ -x \"$app/Contents/MacOS/$exe\" ]; then\n"
            "\t\texec \"$app/Contents/MacOS/$exe\" --user-data-dir=\"$dir\" \"$@\"\n"
            "\tfi\n"
            "done\n"
            "echo 'Claude Desktop (Claude.app) is not installed' >&2\n"
            "exit 1\n")


def _launcher_plist(app: Path) -> str:
    from xml.sax.saxutils import escape
    version = _plist_string(app / "Contents" / "Info.plist", "CFBundleShortVersionString") or "1.0"
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n<dict>\n'
            f"\t<key>CFBundleExecutable</key>\n\t<string>{LAUNCHER_EXE}</string>\n"
            f"\t<key>CFBundleIdentifier</key>\n\t<string>{LAUNCHER_ID}</string>\n"
            f"\t<key>CFBundleName</key>\n\t<string>{LAUNCHER_NAME}</string>\n"
            f"\t<key>CFBundleDisplayName</key>\n\t<string>{LAUNCHER_NAME}</string>\n"
            f"\t<key>CFBundleIconFile</key>\n\t<string>{LAUNCHER_EXE}</string>\n"
            "\t<key>CFBundlePackageType</key>\n\t<string>APPL</string>\n"
            f"\t<key>CFBundleShortVersionString</key>\n\t<string>{escape(version)}</string>\n"
            "\t<key>LSMinimumSystemVersion</key>\n\t<string>11.0</string>\n"
            "\t<key>NSHighResolutionCapable</key>\n\t<true/>\n"
            "</dict>\n</plist>\n")


def _register(bundle: Path) -> None:
    """Have macOS read the app again (its icon among it); tests replace it."""
    import subprocess
    tool = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/"
            "Support/lsregister")
    try:
        subprocess.run([tool, "-f", str(bundle)], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def _launcher_exe(app: Path) -> str:
    return _plist_string(app / "Contents" / "Info.plist", "CFBundleExecutable") or "Claude"


def _launcher_icon(claude_icon: Path, target: Path) -> None:
    """The launcher's icon: Claude's badged, else Claude's as it is, else
    none (the app still starts Desktop)."""
    from . import desktop_badge
    try:
        data = claude_icon.read_bytes()
    except OSError:
        return
    try:
        data = desktop_badge.icon(data)
    except ValueError:
        pass
    try:
        target.write_bytes(data)
    except OSError:
        pass


def add_launcher(app: Path, folder: Path, claude_dir: Optional[Path] = None) -> Path:
    """Make the launcher starting the Desktop at ``app`` on ``folder``
    (magpie ``desktopiso.Add``), its Code tab on ``claude_dir`` when given.
    One of OpenProgram's there already is made again; one that isn't stays,
    and this fails. Its icon is Claude.app's own with OpenProgram's badge
    (magpie ``desktopiso.Icon``), Claude's alone where its picture can't be
    read."""
    import shutil
    import tempfile
    from .engine import AgentConfigError
    target = launcher_path()
    if (target.exists() or target.is_symlink()) and not launcher_mine(target):
        raise AgentConfigError(f"{target} is there already and isn't OpenProgram's", zh=f"{target} 已存在，而且不是 OpenProgram 创建的")
    exe = _launcher_exe(app)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{LAUNCHER_NAME}.app-", dir=target.parent))
    try:
        (tmp / "Contents" / "MacOS").mkdir(parents=True)
        (tmp / "Contents" / "Resources").mkdir(parents=True)
        (tmp / "Contents" / "Info.plist").write_text(_launcher_plist(app), encoding="utf-8")
        script = tmp / "Contents" / "MacOS" / LAUNCHER_EXE
        script.write_text(launcher_script(app, exe, folder, claude_dir), encoding="utf-8")
        script.chmod(0o755)
        icon = _plist_string(app / "Contents" / "Info.plist", "CFBundleIconFile") or "electron.icns"
        icon = Path(icon).name if Path(icon).suffix else f"{Path(icon).name}.icns"
        _launcher_icon(app / "Contents" / "Resources" / icon,
                       tmp / "Contents" / "Resources" / f"{LAUNCHER_EXE}.icns")
        if target.exists():
            shutil.rmtree(target)
        tmp.rename(target)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    _register(target)
    return target


def _ensure_launcher(values: dict[str, Any]) -> None:
    """The launcher as it should be now: made, or made again where Claude.app
    or the Code tab's folder changed."""
    from .engine import AgentConfigError
    app, folder = claude_app(), isolated_dir()
    if app is None or folder is None:
        raise AgentConfigError("Claude Desktop (Claude.app) isn't installed", zh="没有安装 Claude Desktop（Claude.app）")
    folder.mkdir(parents=True, exist_ok=True)
    claude_dir = code_dir(values)
    target = launcher_path()
    want = launcher_script(app, _launcher_exe(app), folder, claude_dir)
    try:
        have = (target / "Contents" / "MacOS" / LAUNCHER_EXE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        have = None
    if launcher_mine(target) and have == want:
        return
    add_launcher(app, folder, claude_dir)


def remove_launcher() -> None:
    """Take the launcher away when OpenProgram made it."""
    import shutil
    target = launcher_path()
    if launcher_mine(target):
        shutil.rmtree(target, ignore_errors=True)


def desktop_instance(command: str) -> bool:
    """A Claude.app process's command line is the Desktop OpenProgram wired
    (magpie ``desktopInstance``): the copy's (``--user-data-dir`` on its
    folder) while it is on, else one on Desktop's own folders (no
    ``--user-data-dir`` at all). The other runs too, and isn't OpenProgram's
    to restart."""
    folder = isolated_dir()
    if folder is not None and isolated_on():
        flag = f" --user-data-dir={folder}"
        at = command.find(flag)
        return at >= 0 and command[at + len(flag):][:1] in ("", " ")
    return " --user-data-dir=" not in command


def reopen_isolated(run: Any) -> Optional[str]:
    """Quit the copy and open its launcher again (magpie ``reopenIsolated``):
    macOS's Quit by bundle can't tell the two Desktops apart, both being
    Claude.app, so the copy's process is sent SIGTERM, which Electron takes
    as a Quit. ``None`` for Desktop on its own folders: the usual Quit."""
    import subprocess
    import time
    from .running import POLL, QUIT_WAIT, find_app
    folder = isolated_dir()
    if folder is None or not isolated_on():
        return None
    launcher = launcher_path()
    if not launcher_mine(launcher):
        return tr(f"{LAUNCHER_NAME}.app isn't in ~/Applications any more. Turn Runs In off and on again.",
                  f"{LAUNCHER_NAME}.app 已不在 ~/Applications 中。请关闭“Runs In”再重新开启。")
    pattern = "^" + re.escape(str(run.exe)) + " .*--user-data-dir=" + re.escape(str(folder)) + "( |$)"
    try:
        subprocess.run(["/usr/bin/pkill", "-TERM", "-f", pattern], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return tr(f"OpenProgram couldn't ask {LAUNCHER_NAME} to quit. Quit it yourself, then open it again.",
                  f"OpenProgram 无法让 {LAUNCHER_NAME} 退出。请自行退出，然后重新打开。")
    deadline = time.monotonic() + QUIT_WAIT
    while find_app(APP) is not None:
        if time.monotonic() > deadline:
            return tr(f"{LAUNCHER_NAME} is still open; it may be asking something in its window. "
                      "Answer it there, or quit it, then open it again.",
                      f"{LAUNCHER_NAME} 仍在运行，可能在窗口中等待你回答。请在那里回答，或退出它，然后重新打开。")
        time.sleep(POLL)
    try:
        subprocess.run(["open", str(launcher)], capture_output=True, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError):
        return tr(f"{LAUNCHER_NAME} quit, but didn't open again. Open it yourself.", f"{LAUNCHER_NAME} 已退出，但没有重新打开。请自行打开。")
    return ""


# Where Desktop reaches the gateway (magpie claudedesktop_gateway.go)
#
# Desktop's built-in SSH remote sessions run its Code tab on another
# machine, which is handed the profile's gateway address and key. They are
# refused when the address is this computer's own (that endpoint is this
# computer, which a remote host cannot reach), and a non-loopback address
# must be https. So Desktop can be given, instead of 127.0.0.1, this
# computer's https address: OpenProgram's own while it is reachable from
# Anywhere (Settings → Devices; Tailscale Funnel), with the agent's own key,
# which the gateway takes from anywhere. Loopback stays the default.
# Desktop's ``sshHostAllowlist``, empty by default in 3p mode, says which
# hosts may be used at all: pointed beyond loopback, the profile is seeded
# once with every host (SSH_SEED), which the user may narrow in Desktop.


def remote_urls() -> list[str]:
    """The https addresses Desktop may be pointed at beyond loopback."""
    try:
        from openprogram.host.security.remote_access import anywhere
        address = anywhere.address()
    except Exception:  # noqa: BLE001 - no Worker here: none
        return []
    return [address.rstrip("/")] if isinstance(address, str) and address.startswith("https://") else []


def _gateway_choices() -> list[tuple[str, str]]:
    return [(url, url) for url in remote_urls()]


def desktop_gateway(pick: Any) -> str:
    """The address Desktop's profile gets for ``pick`` (magpie
    ``desktopGateway``): the one picked while it is still this computer's
    https address (the current one, where it changed since), else ``""``,
    the gateway on loopback."""
    if not isinstance(pick, str) or not pick:
        return ""
    urls = remote_urls()
    if pick.rstrip("/") in urls:
        return pick.rstrip("/")
    return urls[0] if urls else ""


def config_path() -> Path:
    """The file Desktop's row shows: the usual folder's, whichever Desktop is wired."""
    return usual_sets()[0].config


def _doc(path: Path) -> dict[str, Any]:
    """A JSON object file's content, ``{}`` when missing, empty or not one."""
    try:
        text = ConfigText.read(path)
        doc = edit.load("json", text.text, str(path)) if text.exists and text.text.strip() else {}
    except (OSError, ConfigUnreadable):
        return {}
    return doc if isinstance(doc, dict) else {}


def _entries(meta: dict[str, Any]) -> list[Any]:
    entries = meta.get("entries")
    return list(entries) if isinstance(entries, list) else []


def _ours(entry: Any) -> bool:
    return isinstance(entry, dict) and entry.get("id") == PROFILE_ID


def _entry_id(entry: Any) -> str:
    return str(entry.get("id") or "") if isinstance(entry, dict) else ""


def wired(paths: Optional[Paths] = None) -> bool:
    """``_meta.json`` lists or applies OpenProgram's profile."""
    meta = _doc((paths or current_paths()).meta)
    return meta.get("appliedId") == PROFILE_ID or any(_ours(entry) for entry in _entries(meta))


def _wired_any(sets: list[Paths]) -> bool:
    return any(wired(p) for p in sets)


def _our_gateway(url: Any) -> bool:
    """``url`` is this instance's gateway on loopback, or at the https address
    other machines reach it at (magpie ``desktopIsOurGateway``,
    ``desktopOurAddress``)."""
    from urllib.parse import urlparse
    from ..address import worker_base_url
    if not isinstance(url, str):
        return False
    try:
        given, ours = urlparse(url.strip()), urlparse(worker_base_url(stable=True))
        for remote in remote_urls():
            there = urlparse(remote)
            if given.scheme == "https" and given.hostname == there.hostname and \
                    (given.port or 443) == (there.port or 443):
                return True
        if not given.port or given.port != ours.port:
            return False
    except ValueError:
        return False
    host = given.hostname or ""
    return host in ("127.0.0.1", "localhost", "::1") or host == ours.hostname


def _profile_id_ok(profile_id: Any) -> bool:
    return isinstance(profile_id, str) and bool(profile_id) and profile_id != PROFILE_ID \
        and Path(profile_id).name == profile_id and not profile_id.startswith(".")


def _gateway_profile(paths: Paths, profile_id: Any) -> Optional[Path]:
    """The configLibrary profile ``profile_id`` when it is one for this gateway."""
    if not _profile_id_ok(profile_id):
        return None
    path = paths.library / f"{profile_id}.json"
    doc = _doc(path)
    if doc.get("inferenceProvider") != "gateway" or not _our_gateway(doc.get("inferenceGatewayBaseUrl")):
        return None
    return path


def applied_gateway(paths: Paths) -> Optional[Path]:
    """The profile Desktop applies when it is not OpenProgram's own but one
    for its gateway (one imported from another computer by Desktop's
    "Import configuration"): it stays applied (magpie ``desktopAppliedGateway``)."""
    return _gateway_profile(paths, _doc(paths.meta).get("appliedId"))


def three_p(paths: Paths, profile: Path) -> bool:
    """Desktop starts in its 3p mode with ``profile``, as Desktop decides it
    (magpie ``desktop3p``): the profile's disabled chooser, else unless
    Claude-3p's file says "1p"."""
    if _doc(profile).get("disableDeploymentModeChooser") is True:
        return True
    return _doc(paths.config3p).get("deploymentMode") != "1p"


def _key_taken(value: Any, want: str = "") -> bool:
    """The gateway takes ``value`` as Desktop sends it (magpie ``desktopKeyTaken``)."""
    from ..keys import verify_gateway_key
    if not isinstance(value, str) or not value:
        return False
    return value == want or verify_gateway_key(value)


def _escape(name: str) -> str:
    return name.replace(".", "\\.")


def _previous(at: Wiring, path: Path) -> dict[str, Any]:
    return ((at.previous.get("files") or {}).get(str(path)) or {})


# Seeded once (magpie desktopSeedOnce): marked once written or found, and
# never written again, through turning Desktop off and on too.

def _seeds_path() -> Path:
    from ..keys import gateway_dir
    return gateway_dir() / "claude-desktop-seeded.json"


def _seeded(key: str) -> set[str]:
    try:
        doc = json.loads(_seeds_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    marks = doc.get(key or "-") if isinstance(doc, dict) else None
    return set(marks) if isinstance(marks, list) else set()


def _mark_seeds(paths: Paths, remote: bool) -> None:
    """Mark the seeds the profile holds now: written, or the user's own."""
    if not paths.prof.is_file():
        return
    prof = _doc(paths.prof)
    keys = [*SEEDS, *([SSH_SEED[0]] if remote else [])]
    have = _seeded(paths.key)
    marks = have | {key for key in keys if key in prof}
    if marks == have:
        return
    try:
        doc = json.loads(_seeds_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {}
    doc = doc if isinstance(doc, dict) else {}
    doc[paths.key or "-"] = sorted(marks)
    edit.write_atomic(_seeds_path(), json.dumps(doc, indent=2) + "\n")


def _locale_from(sets: list[Paths]) -> Optional[Path]:
    """The config.json, of every set's signed-in userData, that names a
    language: the first set's before the others (magpie ``desktopLocaleFrom``)."""
    for p in sets:
        locale = _doc(p.app).get("locale")
        if isinstance(locale, str) and _LOCALE.match(locale):
            return p.app
    return None


def _wire(at: Wiring) -> list[Write]:
    from .. import desktop
    from .engine import AgentConfigError
    runs_in = at.values.get("runs_in", "")
    if runs_in:
        if isolated_dir() is None:
            raise AgentConfigError("Claude Desktop runs in a folder of its own on macOS only",
                                   zh="Claude Desktop 只在 macOS 上使用独立的文件夹运行")
        if claude_app() is None:
            raise AgentConfigError("Claude Desktop (Claude.app) isn't installed", zh="没有安装 Claude Desktop（Claude.app）")
        target = launcher_path()
        if (target.exists() or target.is_symlink()) and not launcher_mine(target):
            raise AgentConfigError(f"{target} is there already and isn't OpenProgram's", zh=f"{target} 已存在，而且不是 OpenProgram 创建的")
        _code_folder_default(at)
        if isolated_claude_on(at.values):
            _make_code_dir()
    usual = usual_sets()
    sets = [Paths(True)] if runs_in else usual
    rows = desktop.ordered(at.models, at.values)
    source = _locale_from(usual)
    seen = list((at.previous or {}).get("mcp_seen") or [])
    give = desktop_managed.given()
    managed = dict((at.previous or {}).get(desktop_managed.RECORD) or {})
    writes: list[Write] = []
    fresh: list[str] = []
    for paths in sets:
        if not at.syncing and not wired(paths):
            fresh.append(paths.key)
        writes += _wire_set(at, paths, rows, source, carry=not at.syncing or paths.key not in seen,
                            give=give, managed=managed)
    at.record["mcp_seen"] = sorted(set(seen) | {p.key for p in sets})
    at.record[desktop_managed.RECORD] = managed
    at.record[desktop_managed.GIVEN] = desktop_managed.fingerprint(give)
    if not at.syncing:
        at.record["fresh"] = fresh
    for path in code_paths(at.values):
        writes += _code_writes(at, at.models, path)
    return writes


def _managed_servers(paths: Paths, prof: dict[str, Any], saved: dict[str, Any], already: bool,
                     give: list[dict[str, Any]], managed: dict[str, Any],
                     sets: dict[str, Any], deletes: list[str]) -> None:
    """OpenProgram's MCP servers in the profile's managedMcpServers (magpie
    ``syncDesktopManaged``), the names of its entries kept in ``managed``.
    A set newly on the gateway starts from the list its profile kept, the
    user's entries in it, as the rest of that profile comes back after."""
    key = desktop_managed.KEY
    have = desktop_managed.listed(prof)
    ours = list(managed.get(paths.key) or []) if already else []
    if already and paths.key not in managed:
        # the record is gone: an entry as it is given now is OpenProgram's
        ours = [entry["name"] for entry in give
                if any(isinstance(e, dict) and all(e.get(k) == entry[k] for k in ("name", "url")) for e in have or [])]
    current = have if already or key in prof else desktop_managed.listed(saved)
    if have is None or current is None:
        # Desktop can't read it either: left as it is, OpenProgram's names kept
        managed[paths.key] = ours
        return
    entries, mine = desktop_managed.plan(current, ours, give)
    managed[paths.key] = mine
    if entries == have:
        return
    if entries:
        sets[key] = entries
    elif key in prof:
        deletes.append(key)


def _wire_set(at: Wiring, paths: Paths, rows: list[dict[str, Any]], source: Optional[Path],
              carry: bool, give: Optional[list[dict[str, Any]]] = None,
              managed: Optional[dict[str, Any]] = None) -> list[Write]:
    """What one set of Desktop's folders is given (magpie ``desktopOn``)."""
    from .. import desktop
    from .desktop_seal import desktop_open
    meta = _doc(paths.meta)
    entries = _entries(meta)
    already = any(_ours(entry) for entry in entries)
    held = wired(paths)
    writes: list[Write] = []

    # the profile: the gateway's address and key; Desktop's own settings in
    # it kept; the policies seeded once
    prof = _doc(paths.prof)
    kept = _previous(at, paths.prof)
    remote = desktop_gateway(at.values.get("gateway"))
    sets: dict[str, Any] = {
        "inferenceProvider": "gateway",
        "inferenceGatewayBaseUrl": remote + "/gateway/anthropic" if remote else at.base("anthropic"),
        "inferenceGatewayApiKey": at.key,
        "inferenceGatewayAuthScheme": "bearer",
    }
    saved = _saved(paths, meta.get("appliedId"))
    marked = _seeded(paths.key)
    seeds = dict(SEEDS)
    if remote:
        seeds[SSH_SEED[0]] = list(SSH_SEED[1])
    for key, value in seeds.items():
        if key not in marked and key not in prof and key not in saved and key not in (kept.get("originals") or {}):
            sets[key] = value
    deletes: list[str] = [CHOOSER_OFF] if prof.get(CHOOSER_OFF) is True else []
    want = desktop.inference_models(rows, at.values)
    wrote = kept.get("wrote") or {}

    def ours(key: str) -> bool:
        present, current = get_path(prof, key)
        return present and (not kept or (wrote.get(key) or {}).get("set", object()) == current)

    # inferenceModels: OpenProgram's only while it is what it wrote; the
    # user's own list is never written over (magpie desktopSyncModels), and
    # modelDiscoveryEnabled goes with OpenProgram's list (desktopSyncDiscovery)
    listed = False
    if want is not None and ("inferenceModels" not in prof or ours("inferenceModels")):
        sets["inferenceModels"], listed = want, True
    elif want is None and ours("inferenceModels"):
        deletes.append("inferenceModels")
    if listed and desktop.discovers(at.values):
        if "modelDiscoveryEnabled" not in prof or ours("modelDiscoveryEnabled"):
            sets["modelDiscoveryEnabled"] = True
    elif ours("modelDiscoveryEnabled"):
        deletes.append("modelDiscoveryEnabled")

    # a profile for this gateway the user applied since stays applied (below):
    # Desktop reads no servers from OpenProgram's then (magpie DesktopProfiles)
    theirs = applied_gateway(paths) if already else None
    if theirs is None and managed is not None:
        _managed_servers(paths, prof, saved, already, give or [], managed, sets, deletes)
    writes.append(Write(paths.prof, "json", sets=sets, deletes=deletes, listing=True, wired=held))

    # that profile is given a key the gateway takes (magpie
    # desktopKeyApplied): one it takes stays, and so does one Desktop sealed
    # that can't be opened here; the fix is the user's profile's, never put
    # back
    if theirs is not None:
        doc = _doc(theirs)
        opened, known = desktop_open("inferenceGatewayApiKey", doc.get("inferenceGatewayApiKey"))
        if known and not _key_taken(opened, at.key):
            fix: dict[str, Any] = {"inferenceGatewayApiKey": at.key}
            if not doc.get("inferenceGatewayAuthScheme"):
                fix["inferenceGatewayAuthScheme"] = "bearer"
            writes.append(Write(theirs, "json", keep=fix, loose=tuple(fix), listing=True))

    # what the user went to in Desktop since the connect (the Anthropic
    # sign-in, another profile) stays through a reconnect of OpenProgram's own
    automatic = bool(kept) and (at.syncing or bool(at.options.get("automatic")))
    applied_theirs = automatic and meta.get("appliedId") not in (None, PROFILE_ID)
    signs_in = automatic and _doc(paths.config3p).get("deploymentMode") == "1p"

    # _meta.json: OpenProgram's entry, applied
    meta_sets: dict[str, Any] = {}
    if not already:
        meta_sets["entries"] = [*entries, {"id": PROFILE_ID, "name": PROFILE_NAME}]
    if theirs is None and not applied_theirs:
        meta_sets["appliedId"] = PROFILE_ID
    if meta_sets:
        writes.append(Write(paths.meta, "json", sets=meta_sets, wired=held))

    # the language picked signed in with Anthropic (magpie desktopCarryLocale)
    app = source or paths.app
    if app != paths.app3p:
        locale = _doc(app).get("locale")
        if isinstance(locale, str) and _LOCALE.match(locale) and "locale" not in _doc(paths.app3p):
            writes.append(Write(paths.app3p, "json", sets={"locale": locale}))

    # the mode last: until here Desktop still starts as it did
    if not signs_in:
        writes.append(Write(paths.config3p, "json", sets={"deploymentMode": "3p"}, wired=held))
        if paths.config != paths.config3p:  # the copy's mode and 3p file are one
            writes.append(Write(paths.config, "json", sets={"deploymentMode": "3p"}, wired=held))
    # Claude-3p's file is given the MCP servers added signed in (magpie
    # desktopCarryMCP), on a sync too for a set not given them yet
    if carry:
        own = _doc(paths.mcp_from).get("mcpServers")
        have = _doc(paths.config3p).get("mcpServers")
        if paths.mcp_from != paths.config3p and isinstance(own, dict) and (have is None or isinstance(have, dict)):
            servers = {f"mcpServers.{_escape(name)}": server for name, server in own.items()
                       if name not in (have or {})}
            if servers:
                writes.append(Write(paths.config3p, "json", sets=servers, listing=True))
    return writes


def desktop_window(rows: list[dict[str, Any]], picks: dict[str, Any]) -> int:
    """The least window of the models Desktop's Code tab runs Claude Code on
    that it takes one window for, 0 for none (magpie ``claudeDesktopWindow``):
    a model listed by its ``[1m]`` id is 1M whatever this says, and one named
    as a Claude model Claude Code knows has its own."""
    from .. import desktop
    from . import claude_code
    served = [row["id"] for row in rows]
    least = 0
    for row in rows:
        window = int(row.get("context_window") or 0)
        if window <= 0 or desktop.listed_1m(row, picks) or claude_code.claude_name(desktop.claude_looking(row, served)):
            continue
        least = window if not least else min(least, window)
    return least


@dataclass
class CodeModels:
    """What Desktop's Code tab hands Claude Code (magpie ``desktopPlan``'s
    Desktop part): each listed id's window, what each can do, the least
    window of those Claude Code takes one window for, and the models."""
    budgets: list[Any]
    caps: list[tuple[str, list[str]]]
    window: int
    rows: list[dict[str, Any]]


def code_models(rows: list[dict[str, Any]], values: dict[str, Any]) -> CodeModels:
    """Desktop's ids for ``rows`` as its Code tab hands them to Claude Code,
    each one named as a Claude model Claude Code knows left out: that one has
    its own window and levels (magpie ``claudeCapabilities`` with desktop,
    ``desktopPlan``)."""
    from .. import desktop
    from . import claude_code as cc
    rows = desktop.ordered(rows, values)
    data = desktop.models(rows, values, True)
    tiers = desktop.tier_of(values)
    served = [row["id"] for row in rows]
    listed: list[tuple[str, dict[str, Any], bool]] = []
    for row, entry in zip(rows, data):
        model_id = str(entry["id"])
        tier = tiers.get(row["id"])
        listed.append((model_id, row, bool(tier and desktop._runs_as(row, model_id.removesuffix("[1m]"), tier))))
    more = desktop.shared_tiers(values)
    for extra, row in zip(desktop.tier_rows(rows, data, values),
                          [row for row in rows for _ in more.get(row["id"], [])]):
        listed.append((str(extra["id"]), row, False))
    listed = [item for item in listed if not cc.claude_name(item[0])]
    return CodeModels(
        budgets=[cc.Budget(model_id, int(row.get("context_window") or 0), model_id.endswith("[1m]"), behaves)
                 for model_id, row, behaves in listed],
        caps=[(desktop.claude_spelled(model_id, served), desktop._levels(row)) for model_id, row, _ in listed],
        window=desktop_window(rows, values), rows=rows)


# The Code tab in WSL (magpie desktopApply's wslAgents claude@wsl:* Sync and
# claude.go's desktopOn for a distro): Desktop on Windows runs a Code tab
# session whose host is WSL on the distro's Claude Code, which reads the
# distro's ~/.claude/settings.json, and is handed the same ids and no
# window; a running distro's is told them too (a stopped one on the round
# after it starts, never started for it).

def _distros_code() -> list[Path]:
    """The settings.json of each running distro's Claude Code."""
    from . import wsl
    wsl.want(dirs=(".claude",), bins=("claude",))
    # where ~/.claude leads when it is a link there (wsl.Distro.join)
    return [distro.join(".claude") / "settings.json"
            for distro in wsl.running().values() if distro.found(".claude", "claude")]


def code_paths(values: Optional[dict[str, Any]] = None) -> list[Path]:
    """Every Claude Code settings.json Desktop's Code tab runs on."""
    out = [code_settings(values)]
    if sys.platform == "win32":
        out += [path for path in _distros_code() if path not in out]
    return out


def code_models_on(path: Path) -> Optional[CodeModels]:
    """Desktop's models while it is on the gateway and its Code tab runs
    Claude Code on ``path`` (magpie ``desktopOn``), else ``None``."""
    from .. import stash
    from ..conversion import enabled_model_refs
    try:
        record = stash.entry(AGENT_ID)
    except stash.StashUnreadable:
        return None
    if not record:
        return None
    values = dict(record.get("values") or {})
    if Path(path) not in code_paths(values):
        return None
    try:
        rows = enabled_model_refs()
    except Exception:  # noqa: BLE001 - no catalog: nothing to tell
        return None
    return code_models(rows, values)


def _code_writes(at: Wiring, rows: list[dict[str, Any]], path: Path) -> list[Write]:
    """The Claude Code settings Desktop's Code tab runs on, told what Desktop's
    models are (magpie ``claude.go`` ``desktopOnly``, ``desktopPlan``,
    ``putCaps``, ``writeExplore``): each listed model's own context window
    under the largest, which is the window Claude Code is told; what each of
    Desktop's ids can do; and Explore kept off the inherit cap. While Claude
    Code itself is on the gateway at the same file its own models are told
    alike, as it tells Desktop's. A value the user set is theirs."""
    from . import claude_code as cc
    own = None
    for _agent_id, record in cc.connected_on(path):
        if (record.get("values") or {}).get("model"):
            own = cc.own_models(dict(record["values"]), rows)
            break
    written = cc.written_here(path)
    for key, value in (_previous(at, path).get("wrote") or {}).items():
        if isinstance(value, dict) and "set" in value:
            written.setdefault(key, []).append(value["set"])
    sets, deletes = cc.plan_writes(path, rows, own, code_models(rows, at.values), written)
    if not sets and not deletes:
        return []
    cc.adopt_originals(AGENT_ID, path, [*sets, *deletes])
    return [Write(path, "json", sets=sets, deletes=deletes, listing=True, shared=True)]


def _keep_path(paths: Paths) -> Path:
    """Where OpenProgram's profile is kept while a set of Desktop's folders is
    off the gateway, the settings the user made in it from Desktop's window
    among them."""
    from ..keys import gateway_dir
    name = {ISOLATED_KEY: "claude-desktop-isolated-profile.json",
            PACKAGE_KEY: "claude-desktop-package-profile.json"}.get(paths.key, "claude-desktop-profile.json")
    return gateway_dir() / name


def _saved(paths: Paths, applied: Any) -> dict[str, Any]:
    """The settings OpenProgram's profile starts from: the profile as it was
    turned off, else the user's own profile for this gateway applied before
    (magpie desktopOwnGatewayProfile), its address and key left out."""
    saved = _doc(_keep_path(paths))
    if not saved:
        own = _gateway_profile(paths, applied)
        saved = _doc(own) if own is not None else {}
    return {key: value for key, value in saved.items()
            if not key.startswith("inferenceGateway") and key != CHOOSER_OFF}


def _merge_absent(path: Path, extra: dict[str, Any]) -> None:
    doc = _doc(path)
    # each key goes in ahead of the others: last first keeps the order kept
    sets = {_escape(key): value for key, value in reversed(list(extra.items())) if key not in doc}
    if not sets:
        return
    text = ConfigText.read(path)
    text.write(edit.edit("json", text.text or "{}\n", sets=sets, where=str(path)))


def _files(record: dict[str, Any]) -> dict[str, Any]:
    return dict(record.get("files") or {})


def _keep_profile(paths: Paths, record: dict[str, Any]) -> None:
    """Keep OpenProgram's profile as it is before it goes, what OpenProgram
    wrote in it left out but for the policies seeded, which are the user's:
    the settings and MCP servers the user made from Desktop's window come
    back with it (magpie desktopProfile)."""
    from .engine import _ours as written_ours
    doc = _doc(paths.prof)
    if not doc:
        return
    kept = _files(record).get(str(paths.prof)) or {}
    if paths.key not in (record.get(desktop_managed.RECORD) or {}):
        # the connection's record is gone: these can't be told from the user's
        for key in ("inferenceModels", "modelDiscoveryEnabled", desktop_managed.KEY):
            doc.pop(key, None)
    doc.pop(CHOOSER_OFF, None)
    for key, written in (kept.get("wrote") or {}).items():
        if key in SEEDS or key == SSH_SEED[0] or key == desktop_managed.KEY:
            continue
        if written_ours(written, *get_path(doc, key)):
            edit.delete_path(doc, key)
    # OpenProgram's MCP servers out, the user's own staying (magpie desktopManagedDel)
    desktop_managed.take_out(doc, list((record.get(desktop_managed.RECORD) or {}).get(paths.key) or []))
    if doc:
        # it may hold a key: only its owner may read it
        edit.write_atomic(_keep_path(paths), json.dumps(doc, indent=2) + "\n", keep_mode=False)


def _profile_on(paths: Paths, record: dict[str, Any]) -> None:
    """A set newly on the gateway: the profile as it was turned off, else the
    user's own profile for this gateway applied before, starts OpenProgram's."""
    original = (_files(record).get(str(paths.meta)) or {}).get("originals") or {}
    saved = _saved(paths, (original.get("appliedId") or {}).get("value"))
    if saved and paths.prof.exists():
        _merge_absent(paths.prof, saved)
    _keep_path(paths).unlink(missing_ok=True)


def _set_off(paths: Paths, record: dict[str, Any]) -> None:
    """What is left of one set's wiring once its files are put back (magpie
    ``desktopOff``): OpenProgram's entry out of _meta.json where the list
    changed since, the profile applied before applied again, else none, a
    _meta.json OpenProgram made gone once it holds nothing, and the profile
    gone. With no profile applied no "3p" stays in the mode files, whoever
    wrote it: Desktop starts with its own sign-in."""
    from .engine import _copy_path, remove_made
    files = _files(record)
    kept_meta = files.get(str(paths.meta)) or {}
    meta = _doc(paths.meta)
    entries = _entries(meta)
    sets: dict[str, Any] = {}
    deletes: list[str] = []
    if any(_ours(entry) for entry in entries):
        entries = [entry for entry in entries if not _ours(entry)]
        if not entries and kept_meta.get("absent"):
            deletes.append("entries")
        else:
            sets["entries"] = entries
    applied = meta.get("appliedId")
    original = (kept_meta.get("originals") or {}).get("appliedId") or {}
    before = original.get("value") if original.get("had") else None
    ids = [_entry_id(entry) for entry in entries]
    if applied == PROFILE_ID or (applied is not None and applied == before and applied not in ids):
        if before and before != PROFILE_ID and before in ids:
            sets["appliedId"] = before
        else:
            deletes.append("appliedId")
    if sets or deletes:
        text = ConfigText.read(paths.meta)
        text.write(edit.edit("json", text.text, sets=sets, deletes=deletes, where=str(paths.meta)))
        if kept_meta.get("absent") and not _doc(paths.meta):
            paths.meta.unlink(missing_ok=True)
            remove_made(kept_meta)
    if paths.prof.exists():
        paths.prof.unlink(missing_ok=True)
    _copy_path(paths.prof).unlink(missing_ok=True)  # one an earlier version took of its own profile
    remove_made(files.get(str(paths.prof)) or {})
    if not _doc(paths.meta).get("appliedId"):
        for path in dict.fromkeys((paths.config3p, paths.config)):
            if _doc(path).get("deploymentMode") == "3p":
                text = ConfigText.read(path)
                text.write(edit.edit("json", text.text, deletes=["deploymentMode"], where=str(path)))


def _unwire(record: dict[str, Any]) -> None:
    """Before the files are put back: each profile kept as it is, and a
    stopped distro's Claude Code settings left as they are, the distro never
    started for them (magpie's WSL Sync skips a stopped one)."""
    from .. import stash
    from . import wsl
    for paths in current_sets(dict(record.get("values") or {})):
        _keep_profile(paths, record)
    up = {distro.root.lower() for distro in wsl.running().values()} if wsl.on() else set()
    for path in _files(record):
        if path.lower().startswith("\\\\wsl.localhost\\") and \
                not any(path.lower().startswith(root + "\\") for root in up):
            stash.forget_file(AGENT_ID, path)


def _move_off(record: dict[str, Any], values: dict[str, Any]) -> None:
    """Runs In changed while Desktop is on the gateway: what the other
    Desktop was given is put back, its profile kept for the next time (magpie
    ``SetDesktopIsolated``: desktopOff on the one, desktopOn on the other),
    and the Code tab's settings follow it."""
    from .. import stash
    from .engine import _restore_file
    from . import claude_code
    current = current_sets(values)
    others = usual_sets() if isolated_on(values) else ([Paths(True)] if isolated_dir() is not None else [])
    others = [p for p in others if all(p.dir3p != c.dir3p for c in current)]
    code_now = code_settings(values)
    codes = {claude_code.config_path(), isolated_claude_dir() / "settings.json"} - {code_now}
    files = _files(record)

    def under(path: Path, p: Paths) -> bool:
        return any(path == root or root in path.parents for root in {p.dir, p.dir3p})

    stale = [path for path in files if Path(path) in codes or any(under(Path(path), p) for p in others)]
    if not stale:
        return
    leaving = [p for p in others if any(under(Path(path), p) for path in stale)]
    for p in leaving:
        _keep_profile(p, record)
    for path in stale:
        kept = files[path]
        _restore_file(Path(path), kept, kept.get("format") or "json")
        stash.forget_file(AGENT_ID, path)
    for p in leaving:
        _set_off(p, record)


def _on_route(_home: Path, connected: bool, record: dict[str, Any]) -> None:
    values = dict(record.get("values") or {})
    if connected:
        if isolated_on(values):
            _ensure_launcher(values)
        return
    for paths in current_sets(values):
        _set_off(paths, record)
    off_isolated = isolated_on(values)
    if off_isolated:
        remove_launcher()
    try:
        _iso_save(off_isolated=off_isolated)
    except OSError:
        pass


def _after(connected: bool, record: dict[str, Any]) -> None:
    """After every write: the wiring moved where Runs In says, a set newly on
    given the profile it had, the profile kept to its owner, the seeds marked
    and the launcher as it should be."""
    from .. import stash
    from .claude_code import sync_beside
    values = dict(record.get("values") or {})
    if not connected:
        # Claude Code at the same file tells it its own models alone again
        for path in _files(record):
            sync_beside(Path(path), AGENT_ID)
        return
    _move_off(record, values)
    fresh = list(record.get("fresh") or [])
    remote = bool(desktop_gateway(values.get("gateway")))
    for paths in current_sets(values):
        if paths.key in fresh:
            _profile_on(paths, record)
        try:
            os.chmod(paths.prof, 0o600)
        except OSError:
            pass
        _mark_seeds(paths, remote)
    if fresh:
        stash.update(AGENT_ID, fresh=[])
    if isolated_on(values):
        _ensure_launcher(values)
    else:
        remove_launcher()
    for path in code_paths(values):
        sync_beside(path, AGENT_ID)


def _read(sets: list[Paths]) -> list[Paths]:
    """The sets whose wiring counts (magpie ``desktopRead``): the one whose
    Claude-3p Desktop ran in last, or every set when it has run in none."""
    newest, at = 0.0, []
    for p in sets:
        when = desktop_dirs.last_run(p.dir3p)
        if when > newest:
            newest, at = when, [p]
    return at or sets


def _check_set(paths: Paths) -> str:
    """What keeps one set of Desktop's folders off the gateway (magpie ``desktopCheck``)."""
    from ..keys import token_for
    from .desktop_seal import desktop_open
    profile: Optional[Path] = paths.prof
    if _doc(paths.meta).get("appliedId") != PROFILE_ID:
        profile = applied_gateway(paths)
        if profile is None:
            return tr("Claude Desktop uses another gateway configuration now "
                      "(appliedId in configLibrary/_meta.json), not OpenProgram's",
                      "Claude Desktop 现在使用其他网关配置（configLibrary/_meta.json 中的 appliedId），不是 OpenProgram 的配置")
    if not three_p(paths, profile):
        return tr("Claude Desktop's deploymentMode (Claude-3p/claude_desktop_config.json) is 1p now, "
                  "so it signs in with Anthropic rather than using OpenProgram",
                  "Claude Desktop 的 deploymentMode（Claude-3p/claude_desktop_config.json）现在是 1p，因此它登录 Anthropic，不使用 OpenProgram")
    # Desktop seals the key at rest: the one it opens to is the one it sends;
    # one that can't be opened here is unknown, and not said to be changed
    value = _doc(profile).get("inferenceGatewayApiKey")
    opened, known = desktop_open("inferenceGatewayApiKey", value)
    if known and not _key_taken(opened, token_for(AGENT_ID)):
        where = tr(f"Claude Desktop's inferenceGatewayApiKey ({profile.name})",
                   f"Claude Desktop 的 inferenceGatewayApiKey（{profile.name}）")
        if not opened:
            return tr(f"{where} is gone, so it no longer reaches OpenProgram", f"{where}已不存在，因此不再连接到 OpenProgram")
        return tr(f"{where} was changed, so OpenProgram's gateway won't take its requests",
                  f"{where}已被更改，因此 OpenProgram 的网关不会接受它的请求")
    return ""


def _check() -> str:
    """What keeps Desktop off the gateway, ``""`` for nothing (magpie ``Check``)."""
    sets = current_sets()
    if not _wired_any(sets):
        return ""
    for paths in _read(sets):
        message = _check_set(paths)
        if message:
            return message + (f" ({paths.dir3p})" if len(sets) > 1 else "")
    return ""


def _detect() -> bool:
    """Desktop is here (magpie ``detect``): on Windows only its installed
    program says so, as its uninstall leaves %APPDATA%\\Claude behind (one
    still on the gateway stays listed, to be turned off); elsewhere its
    folders, the copy's while it is on, or its app (``desktop_apps``)."""
    from . import desktop_apps
    if sys.platform == "win32":
        return desktop_dirs.installed() or _wired_any(current_sets())
    for found in desktop_dirs.sets():
        if any(folder.is_dir() for folder in found.all()):
            return True
    folder = isolated_dir()
    if folder is not None and isolated_on() and folder.is_dir():
        return True
    return desktop_apps.installed(APP)


# What it says after a change (magpie noticeClaudedesktop1–5, Isolated, IsolatedOff)
NOTICE_ON = ("Claude Desktop reads this at start-up — quit and reopen it. Its Code and Cowork tabs then run on OpenProgram "
             "instead of your Anthropic sign-in. To get the sign-in back, choose Client Default in OpenProgram, then "
             "quit and reopen Desktop.")
NOTICE_ON_ZH = ("Claude Desktop 在启动时读取这项设置；请退出并重新打开。之后它的 Code 和 Cowork 标签页使用 OpenProgram，不使用你的 "
                "Anthropic 登录。要恢复该登录，请在 OpenProgram 中选择“客户端默认”，然后退出并重新打开 Desktop。")
NOTICE_OFF = "Claude Desktop reads this at start-up — quit and reopen it to sign in with Anthropic again."
NOTICE_OFF_ZH = "Claude Desktop 在启动时读取这项设置；请退出并重新打开，以重新登录 Anthropic。"
NOTICE_KEPT = ("Chats and projects from your Anthropic sign-in stay in Desktop's own profile, not shown on "
               "OpenProgram; nothing is deleted, and turning this off brings them back.")
NOTICE_KEPT_ZH = "你的 Anthropic 登录中的对话和项目保留在 Desktop 自己的配置中，使用 OpenProgram 时不显示；没有删除任何内容，停用后会恢复显示。"
NOTICE_BACK = "Your chats and projects from before are back there."
NOTICE_BACK_ZH = "你之前的对话和项目已恢复显示。"
NOTICE_IMPORT = ("To go on with them on OpenProgram, open Settings → Import in Desktop: it can copy in your "
                 "Claude.ai chats and projects and this computer's earlier sessions, and leaves the originals "
                 "as they are.")
NOTICE_IMPORT_ZH = ("要在 OpenProgram 上继续使用它们，请在 Desktop 中打开 Settings → Import：可以复制你在 Claude.ai 的对话和项目，"
                    "以及这台电脑上以前的对话，原件保持不变。")
NOTICE_ISOLATED = (f"Open {LAUNCHER_NAME} from Applications to use Claude Desktop on OpenProgram. "
                   "Your own Claude Desktop stays signed in with Anthropic.")
NOTICE_ISOLATED_ZH = f"从“应用程序”中打开 {LAUNCHER_NAME}，即可在 OpenProgram 上使用 Claude Desktop。你自己的 Claude Desktop 仍登录 Anthropic。"
NOTICE_ISOLATED_OFF = f"Quit {LAUNCHER_NAME} if it is open: it no longer runs on OpenProgram."
NOTICE_ISOLATED_OFF_ZH = f"如果 {LAUNCHER_NAME} 仍打开，请退出它：它已不再使用 OpenProgram。"


def _notice() -> str:
    if isolated_on():
        return tr(NOTICE_ISOLATED, NOTICE_ISOLATED_ZH)
    return tr(f"{NOTICE_ON} {NOTICE_KEPT} {NOTICE_IMPORT}", NOTICE_ON_ZH + NOTICE_KEPT_ZH + NOTICE_IMPORT_ZH)


def _notice_off() -> str:
    if _iso_state().get("off_isolated"):
        return tr(NOTICE_ISOLATED_OFF, NOTICE_ISOLATED_OFF_ZH)
    return tr(f"{NOTICE_OFF} {NOTICE_BACK}", NOTICE_OFF_ZH + NOTICE_BACK_ZH)


def _keep() -> None:
    """While Desktop is on the gateway, a change to OpenProgram's MCP
    servers reaches its profile (magpie ``changeMCP`` syncing each agent
    the library changed for): the servers given now, compared with those
    given last, are written by a sync when they differ. So is a profile that
    hides the Anthropic sign-in (:data:`CHOOSER_OFF`)."""
    import logging
    from .. import stash
    from .engine import AgentConfigError, owned, sync
    try:
        record = stash.entry(AGENT_ID)
    except stash.StashUnreadable:
        return
    if not record:
        return
    now = desktop_managed.fingerprint(desktop_managed.given())
    hidden = any(_doc(paths.prof).get(CHOOSER_OFF) is True for paths in current_sets())
    if record.get(desktop_managed.GIVEN) == now and not hidden:
        return
    try:
        if owned(AGENT_ID):
            sync(AGENT_ID)
    except AgentConfigError as exc:
        logging.getLogger(__name__).info("Claude Desktop's MCP servers not written: %s", exc)
    if record.get(desktop_managed.GIVEN) != now:
        stash.update(AGENT_ID, **{desktop_managed.GIVEN: now})


def _efforts() -> list[tuple[str, str]]:
    from ..desktop import EFFORTS
    return [(level, level) for level in EFFORTS]


def _longest() -> list[tuple[str, str]]:
    from ..desktop import LONGEST
    return [(LONGEST, tr("Only each model's largest window", "每个模型只使用最大的上下文窗口"))]


def agent() -> Agent:
    from ..desktop import TIER_NAMES
    return Agent(
        id=AGENT_ID, name="Claude Desktop", icon="anthropic", kind="app",
        aliases=("claude-desktop", "claude-app"), protocol="anthropic",
        dir=lambda: usual_sets()[0].dir, path=config_path,
        fields=[Field("model", "Model"),
                *(Field(tier, tier.capitalize(), quiet=True) for tier in TIER_NAMES),
                Field("subagent_model", "Subagent model", quiet=True),
                Field("subagent_effort", "Subagent effort", quiet=True, options=_efforts),
                # a model of 1M or more listed once, by its 1M entry
                Field("longest", "Largest Window", quiet=True, options=_longest),
                # this computer, or its https address for SSH remote sessions
                Field("gateway", "Gateway", quiet=True, options=_gateway_choices),
                *([Field("runs_in", "Runs In", quiet=True, options=lambda: list(RUNS_IN)),
                   Field("code_folder", "Code Folder", quiet=True, options=lambda: list(CODE_FOLDERS))]
                  if sys.platform == "darwin" else [])],
        named_key=True, before_copy=True, wire=_wire, on_route=_on_route, unwire=_unwire, after=_after,
        notice=_notice, notice_off=_notice_off, app=APP, check=_check, detect=_detect, detect_only=True,
        keep=_keep,
        # Desktop drops Claude-3p's deploymentMode itself at start, never
        # reads the Claude folder's, and applies a profile the user imports
        # for this gateway: _check says what keeps it off. The policies
        # seeded, a model list the user changes, the MCP servers the user
        # adds beside OpenProgram's and the Code tab's settings the user sets
        # are theirs.
        loose=("deploymentMode", "appliedId", "entries", "inferenceModels", "modelDiscoveryEnabled",
               desktop_managed.KEY, CHOOSER_OFF, *SEEDS, SSH_SEED[0], *CODE_LOOSE),
        # connected on the files' word: the record of it may be lost, or
        # another OpenProgram's
        sign_in="Anthropic", wired=lambda: _wired_any(usual_sets()),
    )
