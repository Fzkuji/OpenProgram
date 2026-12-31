"""Whether an agent's desktop app is installed here, and its version, on
macOS, Windows and Linux.

After yetone/magpie ``internal/agent/desktopapp.go``,
``desktopapp_windows.go`` and ``desktopapp_xdg.go`` (MIT License, Copyright
(c) yetone). An agent that is a desktop app as well as a CLI (DeepSeek
Harness Desktop, the Codex app) reads the same folder as the
CLI, so with the app installed and no CLI its folder is no leftover, and its
row shows the app's version. :data:`DESKTOP` names each such agent's builds
(the :class:`App` its module declares, with where it installs on each
system). An app is installed:

* on macOS, where its bundle is (``base.app_bundles``): in /Applications or
  ~/Applications, a folder of theirs one level down, or wherever Spotlight
  knows its bundle id to be, the Trash aside;
* on Windows, where its executable is under %LOCALAPPDATA%\\Programs, in the
  folder its electron-builder installer registered under its guid (the
  user may pick any), or as a Microsoft Store package;
* on Linux, in the folder its vendor's package installs to, in one others'
  packages install to (/opt, /usr/lib), or where a desktop entry of its own
  (an AppImage's) runs it from.

Every Agents read asks this of every agent, so /Applications' subfolders,
each Info.plist and each applications/ folder are read again only once they
changed, and Spotlight is asked once for every known bundle id and then
every five minutes in the background.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path, PurePath
from typing import Any, Callable, Optional

from . import base
from .base import App

#: The desktop apps of each agent, the first build first, as ``(module,
#: attribute)`` of the :class:`App` (or tuple of them) its module declares,
#: or the apps themselves (magpie ``desktopApps``).
DESKTOP: dict[str, tuple[Any, ...]] = {
    "codex": (("codex", "CODEX_APP"),),
    # the community's DSH NEXT and DSH Desktop (anywhere-labs/dsh-desktop)
    # run the same dsh on ~/.dsh's desktop profile; DSH Desktop Beta keeps
    # ~/.dsh-beta and is left out
    "dsh": (("dsh", "APP"),
            App("ai.deepseek.dsh.desktop.next", ("DSH NEXT.app",), win="DSH NEXT/DSH NEXT.exe",
                guid="4a513c97-f710-5eb4-97f6-b8e556e2c341", linux_dirs=("/opt/DSH NEXT",),
                linux_exe="dsh-desktop-next", linux_name="DSH NEXT"),
            App("ai.deepseek.dsh.desktop", ("DSH Desktop.app",), win="DSH Desktop/DSH Desktop.exe",
                guid="85820364-4c28-594e-b046-8896b3669248", linux_dirs=("/opt/DSH Desktop",),
                linux_exe="dsh-desktop", linux_name="DSH Desktop")),
    "antigravity": (("antigravity", "APP"),),
}

_resolved: dict[str, tuple[App, ...]] = {}


def apps_of(agent_id: str) -> tuple[App, ...]:
    """The desktop app builds of an agent, ``()`` for one with none."""
    if agent_id in _resolved:
        return _resolved[agent_id]
    found: list[App] = []
    for entry in DESKTOP.get(agent_id, ()):
        if isinstance(entry, App):
            found.append(entry)
            continue
        import importlib
        value = getattr(importlib.import_module(f"{__package__}.{entry[0]}"), entry[1])
        found.extend(value if isinstance(value, tuple) else (value,))
    _resolved[agent_id] = tuple(found)
    return _resolved[agent_id]


def has_app(agent: Any) -> bool:
    """The agent's desktop app is installed here (magpie ``HasApp``); its
    restartable app's bundle counts too."""
    if getattr(agent, "app", None) is not None and base.app_bundles(agent.app):
        return True
    return any(installed(app) for app in apps_of(agent.id))


def app_version(agent: Any) -> str:
    """The version of the agent's desktop app installed here, ``""`` for none
    or one that doesn't say (magpie ``AppVersion``)."""
    for app in apps_of(agent.id):
        found = version(app)
        if found:
            return found
    return ""


def any_installed(apps: Any) -> bool:
    """Any of ``apps`` (one :class:`App` or several builds) is installed here."""
    return any(installed(app) for app in ((apps,) if isinstance(apps, App) else apps))


def removed(apps: Any) -> bool:
    """The desktop app is gone from this computer though something of it (its
    data folder) is left: on macOS no bundle of any of its builds, in the app
    folders or where Spotlight has one (magpie ``macAppRemoved``); on Windows
    and Linux none of the builds that say where they install there is
    installed. A build that doesn't say is never taken as removed there, and
    its folder counts as it is."""
    builds = (apps,) if isinstance(apps, App) else tuple(apps)
    if sys.platform == "darwin":
        return not any(base.app_bundles(app) for app in builds)
    if sys.platform == "win32":
        known = [app for app in builds if app.win or app.guid or app.store]
    else:
        known = [app for app in builds if app.linux or app.linux_dirs or app.linux_name]
    return bool(known) and not any(installed(app) for app in known)


def installed(app: App) -> bool:
    """Whether ``app`` is installed on this computer (magpie ``desktopApp.installed``)."""
    if base.app_bundles(app) or version(app) or linux_dir(app) or linux_app_installed(app):
        return True
    if sys.platform != "win32" or not app.win:
        return False
    programs = local_programs()
    if programs is not None and (programs / app.win).is_file():
        return True
    return bool(registered(app)[0])


def version(app: App) -> str:
    """The version of ``app`` installed here: its bundle's
    CFBundleShortVersionString, its Store package's, what its installer
    registered, or its Linux package's; ``""`` when it isn't or doesn't say."""
    if sys.platform == "darwin":
        for bundle in mac_bundles(app):
            info = bundle_info(bundle)
            if info is not None and info.get("id") == app.bundle_id and info.get("version"):
                return info["version"]
    if app.store and sys.platform == "win32":
        found = store_app_version(store_packages(), app.store, app.publisher)
        if found:
            return found
    folder, registered_version = registered(app)
    if folder:
        return registered_version
    return linux_version(app)


# macOS

#: How recent a folder's or file's change may be for what was read of it to
#: be read again rather than trusted (magpie ``racyDir``).
RACY = 2.0

_subs: dict[str, tuple[float, list[str]]] = {}
_plists: dict[str, tuple[float, int, dict[str, str]]] = {}
_cache_lock = threading.Lock()


def app_folders() -> list[Path]:
    """Where a Mac keeps apps: /Applications and ~/Applications (in a test,
    /Applications under the test's home: never the developer's own apps)."""
    return [system_dir("/Applications"), Path.home() / "Applications"]


def mac_bundles(app: App) -> list[Path]:
    """Where ``app``'s bundle may be on a Mac, the likeliest first: under one
    of its names in the app folders, or in a folder of theirs one level down
    that is no bundle (/Applications/AI/DeepSeek Harness.app), then where
    Spotlight has its bundle id. A caller still reads each one's Info.plist."""
    out: list[Path] = []
    for folder in app_folders():
        out.extend(folder / name for name in app.names)
        for sub in folder_subs(folder):
            out.extend(Path(sub) / name for name in app.names)
    if app.bundle_id:
        for path in spotlight_apps(app.bundle_id):
            if path.endswith(".app") and Path(path) not in out:
                out.append(Path(path))
    return out


def folder_subs(folder: Path) -> list[str]:
    """``folder``'s subfolders that are no bundle, kept while its time stays."""
    key = str(folder)
    try:
        mod = os.stat(key).st_mtime
    except OSError:
        return []
    with _cache_lock:
        kept = _subs.get(key)
    if kept is not None and kept[0] == mod and time.time() - mod > RACY:
        return kept[1]
    try:
        entries = list(os.scandir(key))
    except OSError:
        return []
    subs = []
    for entry in entries:
        name = entry.name
        if name.endswith(".app") or name.startswith("."):
            continue
        try:
            if entry.is_dir():
                subs.append(entry.path)
        except OSError:
            continue
    with _cache_lock:
        _subs[key] = (mod, subs)
    return subs


def bundle_info(bundle: Path) -> Optional[dict[str, str]]:
    """What a bundle's Info.plist says of it (``id``, ``version``, ``exe``,
    each when it says one), ``None`` when there is none; kept while the file's
    size and time stay."""
    import plistlib
    path = os.path.join(str(bundle), "Contents", "Info.plist")
    try:
        stat = os.stat(path)
    except OSError:
        return None
    with _cache_lock:
        kept = _plists.get(path)
    if kept is not None and kept[0] == stat.st_mtime and kept[1] == stat.st_size and time.time() - stat.st_mtime > RACY:
        return kept[2]
    try:
        with open(path, "rb") as handle:
            data = plistlib.load(handle)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None
    info = {}
    for name, key in (("id", "CFBundleIdentifier"), ("version", "CFBundleShortVersionString"),
                      ("exe", "CFBundleExecutable")):
        value = data.get(key) if isinstance(data, dict) else None
        if isinstance(value, str) and value.strip():
            info[name] = value.strip()
    with _cache_lock:
        _plists[path] = (stat.st_mtime, stat.st_size, info)
    return info


# Spotlight (magpie spotlightApps)

#: How long Spotlight's answer is kept before it is asked again in the background.
SPOTLIGHT_FRESH = 300.0
#: Spotlight is never asked in a test unless one turns this on: it would
#: find the developer's own apps.
SPOTLIGHT_IN_TESTS = False
#: What separates a path from its bundle id in ``mdfind -attr``'s lines.
SPOTLIGHT_ATTR = "   kMDItemCFBundleIdentifier = "

_spotlight: dict[str, Any] = {"m": None, "at": 0.0, "asking": False, "settled": None}
_spotlight_lock = threading.Lock()


def spotlight_ask(ids: list[str]) -> Optional[dict[str, list[str]]]:
    """Spotlight's bundles of each of ``ids``, in one ``mdfind``; ``None``
    when it failed, so the answer before it stays."""
    query = " || ".join(f"kMDItemCFBundleIdentifier == '{bundle_id}'" for bundle_id in ids)
    try:
        out = subprocess.run(["mdfind", "-attr", "kMDItemCFBundleIdentifier", query],
                             capture_output=True, text=True, timeout=5, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return spotlight_parse(out, ids)


def spotlight_parse(out: str, ids: list[str]) -> dict[str, list[str]]:
    """``mdfind -attr kMDItemCFBundleIdentifier``'s lines as each id's paths;
    an app dragged to the Trash, as a Mac app is uninstalled, is still in
    Spotlight but isn't installed."""
    found: dict[str, list[str]] = {bundle_id: [] for bundle_id in ids}
    for line in out.split("\n"):
        at = line.rfind(SPOTLIGHT_ATTR)
        if at < 0:
            continue
        path, bundle_id = line[:at].strip(), line[at + len(SPOTLIGHT_ATTR):].strip()
        if bundle_id in found and path and not in_trash(path):
            found[bundle_id].append(path)
    return found


def in_trash(path: str) -> bool:
    """``path`` is in a Mac's Trash: the user's ~/.Trash, or a volume's .Trashes."""
    return "/.Trash/" in path or "/.Trashes/" in path


def spotlight_apps(bundle_id: str) -> list[str]:
    """The bundles Spotlight has with ``bundle_id``, on a Mac; none elsewhere
    or in a test. The first ask waits; later ones are given the kept answer
    while one thread asks again once it is older than :data:`SPOTLIGHT_FRESH`."""
    if sys.platform != "darwin" or (os.environ.get("PYTEST_CURRENT_TEST") and not SPOTLIGHT_IN_TESTS):
        return []
    with _spotlight_lock:
        kept = _spotlight["m"]
        if kept is not None and bundle_id in kept:
            if time.monotonic() - _spotlight["at"] >= SPOTLIGHT_FRESH and not _spotlight["asking"]:
                _spotlight["asking"] = True
                threading.Thread(target=_spotlight_refresh, daemon=True, name="spotlight-apps").start()
            return list(kept[bundle_id])
        # the first ask, or an id it hasn't been asked about: wait for it, once for every caller
        if not _spotlight["asking"]:
            _spotlight["asking"] = True
            _spotlight["settled"] = threading.Event()
            threading.Thread(target=_spotlight_refresh, daemon=True, name="spotlight-apps").start()
        settled = _spotlight["settled"]
    if settled is not None:
        settled.wait(10)
    with _spotlight_lock:
        return list((_spotlight["m"] or {}).get(bundle_id) or [])


def _spotlight_refresh() -> None:
    ids = sorted(base.KNOWN_BUNDLE_IDS)
    found = spotlight_ask(ids)
    with _spotlight_lock:
        if found is not None or _spotlight["m"] is None:
            # an id asked for that no answer has is taken as none, not asked again each time
            _spotlight["m"] = {**{bundle_id: [] for bundle_id in ids}, **(found or {})}
        _spotlight["at"] = time.monotonic()
        _spotlight["asking"] = False
        if _spotlight["settled"] is not None:
            _spotlight["settled"].set()
            _spotlight["settled"] = None


# Windows

#: ``(hive, key, value name) -> value``, ``""`` for none: the registry as
#: read here; tests give their own.
RegistryRead = Callable[[str, str, str], str]

APPX_PACKAGES = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"


def local_programs() -> Optional[Path]:
    """%LOCALAPPDATA%\\Programs, where a per-user installer puts an app."""
    local = os.environ.get("LOCALAPPDATA")
    return Path(local) / "Programs" if local else None


def read_registry(hive: str, key: str, name: str) -> str:
    """A string value under HKCU or HKLM, the 64-bit view then the 32-bit one."""
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return ""
    root = winreg.HKEY_LOCAL_MACHINE if hive == "HKLM" else winreg.HKEY_CURRENT_USER
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(root, key, 0, winreg.KEY_QUERY_VALUE | view) as opened:
                value, _kind = winreg.QueryValueEx(opened, name)
        except OSError:
            continue
        if isinstance(value, str) and value:
            return value
    return ""


def _store_packages() -> list[str]:
    """The Store package full names registered for the current user, read
    from the AppX registry: no PowerShell, no access to WindowsApps."""
    if sys.platform != "win32":
        return []
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return []
    names = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPX_PACKAGES, 0, winreg.KEY_ENUMERATE_SUB_KEYS) as key:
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


#: The Store packages of this computer; tests give their own.
store_packages: Callable[[], list[str]] = _store_packages


def store_app_version(packages: list[str], name: str, publisher: str) -> str:
    """The newest version of an app among Store package full names
    (``name_version_architecture_resourceid_publisher``). Only the main
    package counts, the one with no resource id: the registry keeps a
    resource package of a version the main one has moved past."""
    prefix, suffix = name + "_", "_" + publisher
    newest: Optional[tuple[int, ...]] = None
    found = ""
    for package in packages:
        if not package.startswith(prefix) or not package.endswith(suffix):
            continue
        fields = package[len(prefix):len(package) - len(suffix)].split("_")
        if len(fields) != 3 or fields[2] != "":
            continue
        parts = fields[0].split(".")
        if len(parts) != 4 or not all(part.isdigit() and int(part) < 65536 for part in parts):
            continue
        numbers = tuple(int(part) for part in parts)
        if newest is None or numbers > newest:
            newest, found = numbers, fields[0]
    return found


def registered_in(guid: str, read: RegistryRead) -> tuple[str, str]:
    """The folder and version an electron-builder installer registered the
    app with ``guid`` under: Software\\<guid>'s InstallLocation, else its
    Uninstall entry's InstallLocation, else the folder of its DisplayIcon or
    UninstallString; per user (HKCU) first, then for all users (HKLM)."""
    uninstall = "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\" + guid
    for hive in ("HKCU", "HKLM"):
        at = read(hive, "Software\\" + guid, "InstallLocation")
        if not at:
            at = read(hive, uninstall, "InstallLocation")
        for name in ("DisplayIcon", "UninstallString"):
            if at:
                break
            at = registered_exe_dir(read(hive, uninstall, name))
        at = at.strip().strip('"')
        if at:
            return at, read(hive, uninstall, "DisplayVersion")
    return "", ""


def registered_exe_dir(value: str) -> str:
    """The folder of the program a registry value names (``D:\\tools\\dsh\\DeepSeek
    Harness.exe,0``, ``"…\\Uninstall X.exe" /currentuser``), ``""`` for none."""
    value = (value or "").strip()
    if value.startswith('"'):
        end = value.find('"', 1)
        if end >= 0:
            value = value[1:end]
    else:
        at = value.lower().rfind(".exe")
        if at >= 0:
            value = value[:at + len(".exe")]
    if not value.lower().endswith(".exe"):
        return ""
    cut = max(value.rfind("\\"), value.rfind("/"))
    return value[:cut] if cut > 0 else ""


def _registered_windows_app(guid: str) -> tuple[str, str]:
    if sys.platform != "win32":
        return "", ""
    return registered_in(guid, read_registry)


#: What the installer registered for a guid on this computer; tests give their own.
windows_registered: Callable[[str], tuple[str, str]] = _registered_windows_app


def registered(app: App) -> tuple[str, str]:
    """The folder ``app``'s installer registered, where its executable is,
    and the version it registered; ``("", "")`` for none."""
    if not app.guid or not app.win:
        return "", ""
    folder, found = windows_registered(app.guid)
    if not folder or not (Path(folder) / PurePath(app.win).name).is_file():
        return "", ""
    return folder, (found or "").strip()


# Linux

#: A root the system folders (/Applications, /opt, /usr/lib, /usr/share)
#: are read under; tests point it at a folder of their own.
SYSTEM_ROOT = ""


def system_dir(path: str) -> Path:
    """A system folder as read here: under :data:`SYSTEM_ROOT` when set, and
    in a test under the test's home, so no test reads the machine's own apps
    (magpie ``proc.SystemDirs``)."""
    root = SYSTEM_ROOT or (str(Path.home() / ".system") if os.environ.get("PYTEST_CURRENT_TEST") else "")
    if root and os.path.isabs(path):
        return Path(root) / path.lstrip("/")
    return Path(path)


def _on_linux() -> bool:
    return sys.platform not in ("darwin", "win32")


def linux_dir(app: App) -> Optional[Path]:
    """The folder the app's own Linux package installed it to, when it is there."""
    if not app.linux or not _on_linux():
        return None
    folder = system_dir(app.linux)
    return folder if (folder / "resources" / "linux-package-metadata.json").is_file() else None


_PACKAGE_VERSION = re.compile(r'"version"\s*:\s*"([^"]+)"')


def linux_version(app: App) -> str:
    """The version in the app's Linux package's
    resources/linux-package-metadata.json, ``""`` when it isn't there."""
    folder = linux_dir(app)
    if folder is None:
        return ""
    try:
        text = (folder / "resources" / "linux-package-metadata.json").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    found = _PACKAGE_VERSION.search(text)
    return found.group(1).strip() if found else ""


def linux_app_installed(app: App) -> bool:
    """An app others package for Linux is here: a folder packagers install it
    to holds its program and an Electron app's resources/app.asar (the AUR's,
    a .deb's), or a desktop entry of its Name handling its scheme's links
    runs a program that is there (an AppImage's)."""
    if not app.linux_exe or not _on_linux():
        return False
    for folder in app.linux_dirs:
        where = system_dir(folder)
        if (where / app.linux_exe).is_file() and (where / "resources" / "app.asar").is_file():
            return True
    return any(program_there(program) for program in app_entry_programs(app.linux_name, app.linux_scheme))


def program_there(program: str) -> bool:
    """A desktop entry's program is there: an executable at its path, or one on PATH."""
    if not os.path.isabs(program):
        return shutil.which(program) is not None
    try:
        stat = os.stat(program)
    except OSError:
        return False
    import stat as stat_module
    return not stat_module.S_ISDIR(stat.st_mode) and bool(stat.st_mode & 0o111)


def xdg_data_dirs() -> list[str]:
    """The folders whose applications/ hold desktop entries, the user's first."""
    data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    dirs = [data]
    for folder in (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(os.pathsep):
        if os.path.isabs(folder):
            dirs.append(folder)
    return dirs


def desktop_args(entry: str, link: str) -> Optional[list[str]]:
    """The command line a desktop entry's Exec gives for ``link``, as the
    Desktop Entry Specification reads it: double-quoted arguments with
    backslash escapes, %u and %U the link, %% a %, other field codes dropped,
    the link put last when Exec takes none. ``None`` with no Exec."""
    line = ""
    inside = False
    for raw in entry.split("\n"):
        text = raw.strip()
        if text.startswith("["):
            inside = text == "[Desktop Entry]"
            continue
        key, sep, value = text.partition("=")
        if inside and sep and key.strip() == "Exec":
            line = value.strip()
            break
    argv: list[str] = []
    arg: list[str] = []
    has = quoted = gave = False
    i = 0
    while i < len(line):
        char = line[i]
        if quoted and char == "\\" and i + 1 < len(line):
            i += 1
            arg.append(line[i])
        elif char == '"':
            quoted, has = not quoted, True
        elif not quoted and char in " \t":
            if has:
                argv.append("".join(arg))
            arg, has = [], False
        elif char == "%" and i + 1 < len(line):
            i += 1
            code = line[i]
            if code == "%":
                arg.append("%")
                has = True
            elif code in "uU":
                arg.append(link)
                has = gave = True
        else:
            arg.append(char)
            has = True
        i += 1
    if has:
        argv.append("".join(arg))
    if not argv:
        return None
    if not gave:
        argv.append(link)
    return argv


def app_entry_dirs() -> list[Path]:
    """The folders desktop entries are read from, the user's first."""
    data = xdg_data_dirs()
    if not data:
        return []
    return [Path(data[0]) / "applications", *(system_dir(folder) / "applications" for folder in data[1:])]


def app_entry_programs(name: str, scheme: str) -> list[str]:
    """The programs of the desktop entries named ``name`` handling
    ``scheme``'s links, as the Desktop Entry Specification finds them: the
    first folder with an entry of a file name has the one that counts."""
    programs: list[str] = []
    seen: set[str] = set()
    for folder in app_entry_dirs():
        for file, program in entries_in(folder, name, scheme).items():
            if file in seen:
                continue
            seen.add(file)
            if program:
                programs.append(program)
    return programs


_entries: dict[str, tuple[float, float, dict[str, str]]] = {}


def entries_in(folder: Path, name: str, scheme: str) -> dict[str, str]:
    """The desktop entries in ``folder``, each with the program of one that is
    the app's (``""`` for another's). Read again when the folder's time
    changed, else once a minute (an entry written over in place leaves the
    time), and when it changed within a second of the read."""
    try:
        stat = os.stat(folder)
    except OSError:
        return {}
    import stat as stat_module
    if not stat_module.S_ISDIR(stat.st_mode):
        return {}
    key = f"{folder}\0{name}\0{scheme}"
    with _cache_lock:
        kept = _entries.get(key)
    now = time.time()
    if kept is not None and kept[0] == stat.st_mtime and kept[1] - kept[0] > 1 and now - kept[1] < 60:
        return kept[2]
    try:
        files = list(os.scandir(folder))
    except OSError:
        return {}
    entries = {}
    for entry in files:
        if not entry.name.endswith(".desktop"):
            continue
        try:
            if entry.is_dir():
                continue
            text = Path(entry.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        entries[entry.name] = app_entry_program(text, name, scheme)
    with _cache_lock:
        _entries[key] = (stat.st_mtime, now, entries)
    return entries


def app_entry_program(entry: str, name: str, scheme: str) -> str:
    """The program a desktop entry runs when it is the app's: its Name is
    ``name``, it handles ``scheme``'s links and isn't Hidden; ``""`` else. A
    program run through env (``Exec=env VAR=x prog``) is ``prog``."""
    keys: dict[str, str] = {}
    inside = False
    for raw in entry.split("\n"):
        line = raw.strip()
        if line.startswith("["):
            inside = line == "[Desktop Entry]"
            continue
        key, sep, value = line.partition("=")
        if inside and sep and not keys.get(key.strip()):
            keys[key.strip()] = value.strip()
    if keys.get("Name") != name or keys.get("Hidden") == "true" or keys.get("Type", "") not in ("", "Application"):
        return ""
    if "x-scheme-handler/" + scheme not in (keys.get("MimeType") or "").split(";"):
        return ""
    argv = desktop_args(entry, "") or []
    if argv and argv[0] == "env":
        argv = argv[1:]
        while argv and "=" in argv[0]:
            argv = argv[1:]
    return argv[0] if argv else ""
