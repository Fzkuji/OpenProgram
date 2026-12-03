"""Claude Desktop's folders: the one place its agent and the gateway ask.

After yetone/magpie ``internal/desktopdir/desktopdir.go`` (MIT License,
Copyright (c) yetone). On macOS they are ``~/Library/Application
Support/Claude`` and ``Claude-3p``, on Linux ``$XDG_CONFIG_HOME/Claude`` and
``Claude-3p``. On Windows Desktop's own data (its claude_desktop_config.json,
Cowork's sessions and skills) is ``%APPDATA%\\Claude``, its 3p mode's is
``%LOCALAPPDATA%\\Claude-3p``, and the mode is written into
``%LOCALAPPDATA%\\Claude``.

Desktop installed from the setup.exe that installs an MSIX package runs
packaged, and Windows keeps what it writes under %APPDATA% and %LOCALAPPDATA%
in the package's own folders instead::

    %LOCALAPPDATA%\\Packages\\Claude_<publisher>\\LocalCache\\Roaming\\Claude
    %LOCALAPPDATA%\\Packages\\Claude_<publisher>\\LocalCache\\Local\\Claude(-3p)

(``AnthropicPBC.Claude_<publisher>`` for the Store's package.) Up to 2.x the
packaged app reads the package's copy; from 2.31226 its 3p mode reads the real
``%LOCALAPPDATA%\\Claude-3p``. Which build is installed can't be told from its
folders, so :func:`sets` gives both, the one Desktop last ran in first, and
what Desktop must find goes into each.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional

#: The folder of the Claude Desktop OpenProgram can start on its own: Desktop
#: run with --user-data-dir set to it keeps all its data there, its 3p
#: mode's too, beside the user's own Claude and Claude-3p (magpie
#: ``IsolatedName``).
ISOLATED_NAME = "Claude-OpenProgram-3p"


@dataclass(frozen=True)
class Dirs:
    """Claude Desktop's folders on one computer (magpie ``desktopdir.Dirs``).

    ``data`` is its userData signed in with Anthropic (its
    claude_desktop_config.json with its MCP servers); ``mode`` the Claude
    folder ``deploymentMode`` is written into (``data``, except on Windows);
    ``three_p`` Claude-3p, its whole userData in 3p mode; ``package`` the MSIX
    package's LocalCache folder they are in, ``None`` for a Desktop not
    installed as a package."""

    data: Path
    mode: Path
    three_p: Path
    package: Optional[Path] = None

    def all(self) -> list[Path]:
        out: list[Path] = []
        for path in (self.data, self.mode, self.three_p):
            if path not in out:
                out.append(path)
        return out


def _platform(platform: Optional[str]) -> str:
    return platform or sys.platform


def _getenv(environ: Optional[Mapping[str, str]]) -> Callable[[str], str]:
    source = os.environ if environ is None else environ
    return lambda name: source.get(name) or ""


def _env(getenv: Callable[[str], str], name: str, default: Path) -> Path:
    value = getenv(name)
    return Path(value) if value and os.path.isabs(value) else default


def last_run(*dirs: Path) -> float:
    """When Desktop last ran in any of ``dirs``, its userData folders: the
    time Chromium's "Local State" there was written, 0 for none. A folder
    holding only claude_desktop_config.json (another tool's MCP servers) is
    not one Desktop has run in."""
    newest = 0.0
    for folder in dirs:
        state = Path(folder) / "Local State"
        try:
            if state.is_file():
                newest = max(newest, state.stat().st_mtime)
        except OSError:
            continue
    return newest


def package_dir(local: Path) -> Optional[Path]:
    """The LocalCache folder of Desktop's MSIX package under ``local``
    (%LOCALAPPDATA%): ``Packages\\Claude_<publisher id>``, or the Store's
    ``Packages\\AnthropicPBC.Claude_<publisher id>``, the one Desktop has run
    in first, else the first there is. The publisher id is not assumed."""
    found: list[Path] = []
    for family in ("Claude_*", "AnthropicPBC.Claude_*"):
        try:
            found += [p for p in (Path(local) / "Packages").glob(family) if p.is_dir()]
        except OSError:
            continue
    dirs = sorted(str(p / "LocalCache") for p in found)
    if not dirs:
        return None
    for folder in dirs:
        if last_run(Path(folder) / "Roaming" / "Claude", Path(folder) / "Local" / "Claude-3p"):
            return Path(folder)
    return Path(dirs[0])


def windows_dir(local: Path, three_p: bool) -> Path:
    """``%LOCALAPPDATA%\\Claude`` (or ``Claude-3p``), else the first folder
    there named ``Claude…`` (with ``-3p`` in it or not), as CC Switch finds it."""
    name = "Claude-3p" if three_p else "Claude"
    exact = Path(local) / name
    if exact.exists():
        return exact
    try:
        names = sorted(e.name for e in os.scandir(local)
                       if e.is_dir() and e.name.startswith("Claude") and ("-3p" in e.name) == three_p)
    except OSError:
        names = []
    return Path(local) / names[0] if names else exact


def sets(platform: Optional[str] = None, home: Optional[Path] = None,
         environ: Optional[Mapping[str, str]] = None) -> list[Dirs]:
    """Every set of Desktop's folders (magpie ``desktopdir.Sets``): the one
    found first, then, for an MSIX install, the other of the package's and
    the usual ones, which one build or another of the packaged app reads."""
    platform = _platform(platform)
    home = Path(home) if home is not None else Path.home()
    getenv = _getenv(environ)
    if platform == "darwin":
        root = home / "Library" / "Application Support"
        return [Dirs(root / "Claude", root / "Claude", root / "Claude-3p")]
    if platform == "win32":
        local = _env(getenv, "LOCALAPPDATA", home / "AppData" / "Local")
        roaming = _env(getenv, "APPDATA", home / "AppData" / "Roaming")
        classic = Dirs(roaming / "Claude", windows_dir(local, False), windows_dir(local, True))
        pkg = package_dir(local)
        if pkg is None:
            return [classic]
        packaged = Dirs(pkg / "Roaming" / "Claude", pkg / "Local" / "Claude", pkg / "Local" / "Claude-3p", pkg)
        # the usual folders while Desktop runs there; the package's when only
        # it has run in its own, or ran there last
        usual, there = last_run(classic.data, classic.three_p), last_run(packaged.data, packaged.three_p)
        if usual and not there > usual:
            return [classic, packaged]
        return [packaged, classic]
    root = _env(getenv, "XDG_CONFIG_HOME", home / ".config")
    return [Dirs(root / "Claude", root / "Claude", root / "Claude-3p")]


def find(platform: Optional[str] = None, home: Optional[Path] = None,
         environ: Optional[Mapping[str, str]] = None) -> Dirs:
    """Desktop's folders, the set it reads first (magpie ``desktopdir.Find``)."""
    return sets(platform, home, environ)[0]


def isolated(platform: Optional[str] = None, home: Optional[Path] = None) -> Optional[Path]:
    """The isolated Desktop's folder, ``None`` where Desktop can't run so:
    only macOS has it. Desktop's 3p folder there is its userData with "-3p"
    added unless it ends so already, so --user-data-dir on this folder is
    that folder itself. On Windows the 3p folder is %LOCALAPPDATA%\\Claude-3p
    whatever the userData, so a second one would share the first's."""
    if _platform(platform) != "darwin":
        return None
    home = Path(home) if home is not None else Path.home()
    return home / "Library" / "Application Support" / ISOLATED_NAME


#: The AppX registry key whose subkeys are the current user's package full names.
APPX_PACKAGES = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"


def store_packages() -> list[str]:
    """The package full names registered for the current user on Windows,
    ``[]`` elsewhere (magpie ``windowsStorePackages``)."""
    if sys.platform != "win32":
        return []
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return []
    names: list[str] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPX_PACKAGES, 0, winreg.KEY_READ) as key:
            index = 0
            while True:
                try:
                    names.append(winreg.EnumKey(key, index))
                except OSError:
                    break
                index += 1
    except OSError:
        return []
    return names


def installed(platform: Optional[str] = None, home: Optional[Path] = None,
              environ: Optional[Mapping[str, str]] = None,
              packages: Optional[Callable[[], list[str]]] = None) -> bool:
    """Desktop's program is installed on Windows, whatever folders it has
    (magpie ``desktopInstalled``): Squirrel's
    ``%LOCALAPPDATA%\\AnthropicClaude\\claude.exe``, the MSIX's package
    folder, or the AppX registry's main package of Claude (the Store's or the
    one its setup.exe installs) for a package folder not made yet. False
    elsewhere, where the folders tell."""
    if _platform(platform) != "win32":
        return False
    home = Path(home) if home is not None else Path.home()
    local = _env(_getenv(environ), "LOCALAPPDATA", home / "AppData" / "Local")
    if (local / "AnthropicClaude" / "claude.exe").is_file() or package_dir(local) is not None:
        return True
    for full in (packages or store_packages)():
        # name_version_architecture_resourceid_publisher: the main package,
        # with no resource id
        parts = full.split("_")
        if len(parts) == 5 and parts[3] == "" and parts[0] in ("Claude", "AnthropicPBC.Claude"):
            return True
    return False
