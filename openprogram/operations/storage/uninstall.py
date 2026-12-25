"""``openprogram uninstall``: the program goes, the data only when the person says so.

:func:`look` says what this install consists of and :func:`remove` takes it
away: the login service and the background service, the connections of other
Apps to the model gateway, the command and its entry in ``PATH``, and the
downloaded versions when no other install uses them. With ``data`` the
profile's folder and the App's own data go too.

This command itself runs from the downloaded versions, and Windows deletes no
file of a running program. A program of the operating system deletes them a few
seconds after the command has ended (:func:`_delete_afterwards`).

An App is not removed here: the operating system installed it.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from openprogram.host._platform.language import tr

_log = logging.getLogger(__name__)

#: What the installer puts behind the line it adds to a shell profile (scripts/release/install-release.sh).
PATH_MARK = "# Added by the OpenProgram installer"
#: Why a data folder is not deleted when ``own_folder`` is False.
WHY_KEPT = ("It is a folder you chose with OPENPROGRAM_DATA_DIR, or a link to another one, and may hold something "
            "else. Delete it yourself.")
_WHY_KEPT_ZH = "它是你用 OPENPROGRAM_DATA_DIR 选择的文件夹，或指向其他文件夹的链接，其中可能有别的内容。请自行删除。"


def why_kept() -> str:
    return tr(WHY_KEPT, _WHY_KEPT_ZH)


def says_kept(problem: str) -> bool:
    """Whether one of the problems of :func:`remove` says that the data is still there."""
    return "was kept" in problem or "未删除，仍然保留" in problem


@dataclass
class Install:
    state: Path
    profile: str
    #: Whether ``state`` is the folder of a profile. One that was chosen with OPENPROGRAM_DATA_DIR may hold
    #: something else as well and is never deleted.
    own_folder: bool
    #: The downloaded versions, when this profile has them.
    store: Path | None
    #: The command in the person's PATH that starts them.
    command: Path | None
    #: Where the App keeps its own data.
    app_data: Path | None
    #: The folders or files of installed Apps that use the same data.
    apps: list[str] = field(default_factory=list)
    #: Whether one of them is open.
    app_open: bool = False
    other_profiles: list[Path] = field(default_factory=list)


def _commands() -> list[Path]:
    """Where the installers put the command."""
    chosen = os.environ.get("OPENPROGRAM_BIN_DIR")
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return [Path(chosen or os.path.join(local, "OpenProgram", "bin")) / "openprogram.cmd"]
    return [Path(chosen or Path.home() / ".local" / "bin") / "openprogram"]


def _starts(command: Path, store: Path) -> bool:
    """Whether ``command`` is a launcher of the versions in ``store``."""
    try:
        text = command.read_bytes()[:20_000].decode("utf-8", "replace")
    except OSError:
        return False
    # The installers write the path without links.
    return any(os.path.normcase(str(path)) in os.path.normcase(text) for path in (store, os.path.realpath(store)))


def look() -> Install:
    from openprogram.host._platform.processes import process_alive
    from openprogram.operations.self_update.versions.users import users
    from openprogram.state.paths import get_active_profile, get_state_dir

    from .report import app_data_folder

    state = Path(get_state_dir())
    profile = get_active_profile() or ""
    home = Path.home()
    own = state == home / (f".openprogram-{profile}" if profile else ".openprogram") and not state.is_symlink()
    root = state / "runtime"
    store = root if (root / "current").is_file() or (root / "cli").is_dir() else None
    apps = [row["path"] for row in users(root) if row.get("kind") == "app" and row.get("path")
            and os.path.exists(row["path"])]
    app_open = False
    try:
        shell = json.loads((root / "shell.json").read_text(encoding="utf-8"))
        app_open = isinstance(shell.get("pid"), int) and process_alive(shell["pid"])
    except (OSError, ValueError, AttributeError):
        pass        # no App has run from these versions
    app_data = app_data_folder()
    others = [path for path in sorted(home.glob(".openprogram*")) if path != state and path.is_dir()
              and (path.name == ".openprogram" or path.name.startswith(".openprogram-"))]
    return Install(
        state=state, profile=profile, own_folder=own, store=store,
        command=next((path for path in _commands() if store is not None and _starts(path, store)), None),
        app_data=Path(app_data) if app_data else None, apps=apps, app_open=app_open, other_profiles=others)


def remove(found: Install, *, data: bool, say: Callable[[str], object] = print) -> list[str]:
    """Take this install away; what could not be done, in words. ``data`` deletes the profile's folder as well.

    Data is kept when an App still has settings of OpenProgram's in it that could not be put back: what it had
    before is written down there. Nothing is deleted while the background service runs, which writes to it.
    """
    problems: list[str] = []
    if not _stop(problems):
        return problems
    stranded = _disconnect()
    if stranded:
        problems.append(tr("These Apps still use OpenProgram's models, and their own settings could not be put back: "
                           + "; ".join(stranded), "以下 App 仍在使用 OpenProgram 的模型，无法恢复它们自己的设置：" + "；".join(stranded)))
    if found.command is not None:
        _remove_command(found.command, problems)
        say(tr(f"Removed the command {found.command}.", f"已移除命令 {found.command}。"))
    if data and stranded:
        problems.append(tr(f"Your data in {found.state} was kept, because it holds what those Apps had before.",
                           f"{found.state} 中的数据未删除，仍然保留，因为其中有这些 App 原来的设置。"))
        data = False
    if data and not found.own_folder:
        problems.append(tr(f"{found.state} was kept. ", f"{found.state} 未删除，仍然保留。") + why_kept())
        data = False
    late: list[Path] = []
    store_goes = found.store is not None and not found.apps
    if store_goes:
        late.append(found.store)
    elif found.store is not None:
        _leave_store(found.store)
        say(tr(f"The downloaded versions in {found.store} stay: {', '.join(found.apps)} uses them.",
               f"{found.store} 中下载的版本会保留：{'、'.join(found.apps)} 正在使用它们。"))
    if data:
        left = _delete_data(found)
        if left:
            problems.append(tr("These files are in use and were not deleted: " + ", ".join(left[:5])
                               + (f" and {len(left) - 5} more" if len(left) > 5 else ""),
                               "以下文件正在使用，未删除：" + "、".join(left[:5])
                               + (f"，还有 {len(left) - 5} 个" if len(left) > 5 else "")))
        say(tr(f"Deleted your data in {found.state}" + (", except the files named below." if left else "."),
               f"已删除 {found.state} 中的数据" + ("，下面列出的文件除外。" if left else "。")))
    if late:
        _delete_afterwards(late, found.state if data else None)
        say(tr(f"The downloaded versions in {found.store} are deleted a few seconds after this command ends.",
               f"{found.store} 中下载的版本会在此命令结束几秒后删除。"))
    elif data and found.store is None:
        _delete_empty(found.state)
    return problems


def _stop(problems: list[str]) -> bool:
    """Whether the background service is gone, so that nothing writes to the data any more."""
    from openprogram.operations.worker import services
    from openprogram.operations.worker.lifecycle import stop_worker

    if services.is_installed() and services.uninstall() != 0:
        problems.append(tr("The start at login could not be removed.", "无法移除登录时启动。"))
    if stop_worker() != 0:
        problems.append(tr("The background service could not be stopped, so nothing was deleted. Stop it with "
                           "`openprogram worker stop`, then run this again.",
                           "无法停止后台服务，因此没有删除任何内容。请用 `openprogram worker stop` 停止它，然后重新运行此命令。"))
        return False
    return True


def _disconnect() -> list[str]:
    from openprogram.host._platform.keychain import explicit_act
    from openprogram.models.gateway.agents import cli_follow, engine

    for desktop in cli_follow.FOLLOWERS:
        cli_follow.leave(desktop)
    with explicit_act():
        return engine.disconnect_all()


def _remove_command(command: Path, problems: list[str]) -> None:
    names = [command.name]
    if sys.platform == "win32":
        names += ["openprogram.previous.cmd", "openprogram.ps1", "openprogram.previous.ps1"]
    for name in names:
        try:
            command.with_name(name).unlink(missing_ok=True)
        except OSError as error:
            problems.append(tr(f"{command.with_name(name)} could not be deleted: {error.strerror or error}",
                               f"无法删除 {command.with_name(name)}：{error.strerror or error}"))
    try:
        if sys.platform == "win32":
            if not any(command.parent.iterdir()):
                command.parent.rmdir()
            _forget_windows_path(command.parent)
        else:
            _forget_profile_line()
    except OSError as error:
        problems.append(tr(f"{command.parent} could not be taken out of PATH: {error.strerror or error}",
                           f"无法从 PATH 中移除 {command.parent}：{error.strerror or error}"))


def without_mark(text: str) -> str:
    """A shell profile without the line the installer added; every other line as it was."""
    return "".join(line for line in text.splitlines(keepends=True) if not line.rstrip().endswith(PATH_MARK))


def _forget_profile_line() -> None:
    home = Path.home()
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    zsh = Path(os.environ.get("ZDOTDIR") or home)
    for path in (zsh / ".zshrc", home / ".bashrc", home / ".bash_profile", home / ".profile",
                 config / "fish" / "config.fish"):
        try:
            # Bytes that are no UTF-8 stay as they are.
            text = path.read_text(encoding="utf-8", errors="surrogateescape")
        except FileNotFoundError:
            continue
        kept = without_mark(text)
        if kept != text:
            with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as out:
                out.write(kept)


def without_folder(value: str, folder: str) -> str:
    """A Windows ``Path`` value without ``folder``; the other entries as they are written."""
    wanted = folder.rstrip("\\").lower()
    return ";".join(each for each in value.split(";") if each
                    and os.path.expandvars(each).rstrip("\\").lower() != wanted)


def _forget_windows_path(folder: Path) -> None:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            value, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            return
        left = without_folder(str(value), str(folder))
        if left != ";".join(each for each in str(value).split(";") if each):
            winreg.SetValueEx(key, "Path", 0, kind, left)


def _leave_store(store: Path) -> None:
    """Take the command-line install off the list of those that use ``store``."""
    from openprogram.host._platform.runtime_layout import Layout
    from openprogram.operations.self_update.versions.users import unregister

    unregister(store, "cli", str(Layout(store).launcher().parent))


def _delete_data(found: Install) -> list[str]:
    """Delete the profile's folder but for the versions, and the App's own; the files that would not go."""
    from openprogram.operations.self_update.versions.removal import remove_tree
    from openprogram.state.store.record import close_all

    close_all()     # this process has records and logs open, which Windows would not delete
    for handler in list(logging.getLogger().handlers):
        if isinstance(handler, logging.FileHandler):
            handler.close()
            logging.getLogger().removeHandler(handler)
    left: list[str] = []
    for entry in sorted(found.state.iterdir()):
        if found.store is None or entry != found.store:
            left += remove_tree(entry)
    if found.app_data is not None:
        left += remove_tree(found.app_data)
    return left


def _delete_empty(folder: Path) -> None:
    try:
        folder.rmdir()
    except OSError:
        _log.debug("%s stays", folder, exc_info=True)


#: Waits for the command to end, deletes ``$2`` and then ``$3`` if nothing is left in it.
_POSIX = 'while kill -0 "$1" 2>/dev/null; do sleep 1; done; rm -rf -- "$2"; [ -z "$3" ] || rmdir -- "$3" 2>/dev/null'
#: The same for ``cmd``, which has the paths in its environment. The command's own batch file is read to its
#: end within the first three seconds; what is still held after a minute stays.
_WINDOWS = ('ping -n 4 127.0.0.1 >nul & for /l %i in (1,1,60) do @if exist "%OPENPROGRAM_GOES%" '
            '(rmdir /s /q "%OPENPROGRAM_GOES%" 2>nul & ping -n 2 127.0.0.1 >nul) & '
            'if defined OPENPROGRAM_EMPTY rmdir "%OPENPROGRAM_EMPTY%" 2>nul')


def _delete_afterwards(paths: list[Path], empty: Path | None) -> None:
    """Have ``paths`` deleted once this process has ended, and then ``empty`` if nothing is left in it."""
    from openprogram.host._platform.filesystem import filesystem_path
    from openprogram.host._platform.process_ownership import process_tree_popen_kwargs

    for path in paths:
        if sys.platform == "win32":
            root = os.environ.get("SystemRoot", r"C:\Windows")
            environment = {**os.environ, "OPENPROGRAM_GOES": filesystem_path(path)}
            environment.pop("OPENPROGRAM_EMPTY", None)
            if empty is not None:
                environment["OPENPROGRAM_EMPTY"] = str(empty)
            shell = os.path.join(root, "System32", "cmd.exe")
            subprocess.Popen(f'"{shell}" /d /v:off /s /c "{_WINDOWS}"', env=environment, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, **process_tree_popen_kwargs())
        else:
            subprocess.Popen(
                ["/bin/sh", "-c", _POSIX, "sh", str(os.getpid()), str(path), str(empty or "")], cwd="/",
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True, **process_tree_popen_kwargs())


__all__ = ["Install", "PATH_MARK", "look", "remove", "without_folder", "without_mark"]
