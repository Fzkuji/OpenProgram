"""Show a file in the file manager, or start an exported application, on this computer.

This computer is the one the worker runs on, which a client may be far from.
"""
from __future__ import annotations

import ntpath
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping

from openprogram.host._platform.language import Both
from openprogram.host._platform.process_ownership import process_tree_popen_kwargs
from openprogram.host._platform.terminal import cmd_script_arguments


class NoFileManager(OSError):
    """This host has no file manager to show a file in; the message says why."""


def reveal_command(target: str, platform: str | None = None,
                   which: Callable[[str], str | None] | None = None,
                   environ: Mapping[str, str] | None = None) -> list[str] | str:
    """The command that selects ``target`` in the file manager.

    Windows gets one command line, not an argument list: Explorer reads
    ``/select,"<path>"`` itself and takes a quoted ``"/select,<path>"``,
    which is what an argument list becomes for a path with a space, as a
    folder name. Explorer also needs backslashes. A Windows path cannot
    contain a quote, so quoting it is complete.

    Linux has no verb for "select this file" that every desktop honours, so
    the containing folder opens; without a graphical session or ``xdg-open``
    there is nothing to open it with.
    """
    platform = sys.platform if platform is None else platform
    environ = os.environ if environ is None else environ
    if platform == "darwin":
        return ["open", "-R", target]
    if platform == "win32":
        return f'explorer.exe /select,"{ntpath.normpath(target)}"'
    if not (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY")):
        raise NoFileManager(Both("This computer has no graphical session to show the file in.",
                                 "这台电脑没有桌面会话，无法显示文件。"))
    opener = (which or shutil.which)("xdg-open")
    if opener is None:
        raise NoFileManager(Both("Showing a file on Linux needs xdg-open (the xdg-utils package).",
                                 "在 Linux 上显示文件需要 xdg-open（xdg-utils 软件包）。"))
    return [opener, target if os.path.isdir(target) else os.path.dirname(target)]


def open_command(target: str, platform: str | None = None,
                 environ: Mapping[str, str] | None = None) -> list[str]:
    """The command that starts an exported standalone application.

    ``target`` is an ``.app`` on macOS and elsewhere a folder, whose launcher
    is ``run.cmd`` or ``run.sh`` (``programs/_host/ui/export.py``).
    """
    platform = sys.platform if platform is None else platform
    environ = os.environ if environ is None else environ
    if platform == "darwin":
        return ["open", target]
    if platform == "win32":
        return cmd_script_arguments(ntpath.join(ntpath.normpath(target), "run.cmd"), [])
    if not (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY")):
        raise NoFileManager(Both("This computer has no graphical session to open the application.",
                                 "这台电脑没有桌面会话，无法打开应用。"))
    return ["/bin/sh", os.path.join(target, "run.sh")]


def open_application(target: str) -> None:
    """Start an exported standalone application, as a double click on it does.

    It gets none of this process's own settings: an exported application has
    its own data folder and Python.
    """
    command = open_command(target)
    if sys.platform != "darwin":
        launcher = os.path.join(target, "run.cmd" if sys.platform == "win32" else "run.sh")
        if not os.path.isfile(launcher):
            raise FileNotFoundError(Both(f"{launcher} does not exist", f"{launcher} 不存在"))
    environment = {name: value for name, value in os.environ.items()
                   if not name.upper().startswith(("OPENPROGRAM_", "PYTHON"))}
    subprocess.Popen(command, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, **process_tree_popen_kwargs())
