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


# macOS bundle/package directories that LaunchServices or Finder would launch
# or open in another app instead of showing a folder listing.
_MACOS_BUNDLE_EXTENSIONS = frozenset({
    ".action", ".app", ".appex", ".bundle", ".component", ".dext", ".driver",
    ".framework", ".kext", ".key", ".mdimporter", ".mpkg", ".numbers",
    ".pages", ".pkg", ".plugin", ".prefpane", ".qlgenerator", ".rtfd",
    ".saver", ".scptd", ".wdgt", ".workflow", ".xcodeproj", ".xcworkspace",
    ".xpc",
})


def _is_macos_bundle(target: str) -> bool:
    cleaned = target.rstrip("/")
    if os.path.splitext(cleaned)[1].lower() in _MACOS_BUNDLE_EXTENSIONS:
        return True
    return os.path.isfile(os.path.join(cleaned, "Contents", "Info.plist"))


# Open a directory in Finder without activating unrelated Finder windows:
# LaunchServices' ``open`` / ``NSWorkspace.openURL`` activates with
# ``NSApplicationActivateAllWindows``, pulling every background Finder window
# over OpenProgram. Opening with ``activates = false`` and then calling
# ``activateWithOptions(2)`` (``NSApplicationActivateIgnoringOtherApps`` only,
# bit 0 ``AllWindows`` unset) raises only the newly opened/focused Finder
# window, without AppleEvents / Automation TCC prompts.
_MACOS_OPEN_FOLDER_JXA = (
    'ObjC.import("AppKit");'
    "function run(argv){"
    "var ws=$.NSWorkspace.sharedWorkspace;"
    'var appUrl=ws.URLForApplicationWithBundleIdentifier("com.apple.finder");'
    "if(!appUrl||appUrl.isNil())return;"
    "var cfg=$.NSWorkspaceOpenConfiguration.configuration;"
    "cfg.activates=false;"
    "var done=false,failed=false,app=null;"
    "ws.openURLsWithApplicationAtURLConfigurationCompletionHandler("
    "$([$.NSURL.fileURLWithPath(argv[0])]),appUrl,cfg,"
    "function(running,err){"
    "if(err&&!err.isNil())failed=true;"
    "else if(running&&!running.isNil())app=running;"
    "done=true;"
    "}"
    ");"
    "var end=$.NSDate.dateWithTimeIntervalSinceNow(3.0);"
    "while(!done&&end.timeIntervalSinceNow>0){"
    "$.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.01));"
    "}"
    "if(failed)return;"
    "if(!app){"
    'var list=$.NSRunningApplication.runningApplicationsWithBundleIdentifier("com.apple.finder");'
    "if(list.count>0)app=list.objectAtIndex(0);"
    "}"
    "if(app)app.activateWithOptions(2);"
    "}"
)


def open_folder_command(target: str, platform: str | None = None,
                        which: Callable[[str], str | None] | None = None,
                        environ: Mapping[str, str] | None = None) -> list[str] | str:
    """The command that opens directory ``target`` in a file manager window.

    On macOS, Finder opens normal directories directly via ``NSWorkspace``
    without raising unrelated Finder windows; application and document
    bundles fall back to ``open -R`` so opening a folder link never
    launches an app or script package.

    On Windows, Explorer receives one quoted command line so paths with
    spaces or commas open the folder directly.

    On Linux, ``xdg-open`` opens the directory in the desktop file manager.
    """
    platform = sys.platform if platform is None else platform
    environ = os.environ if environ is None else environ
    if platform == "darwin":
        if _is_macos_bundle(target):
            return ["open", "-R", target]
        return ["osascript", "-l", "JavaScript", "-e", _MACOS_OPEN_FOLDER_JXA, "--", target]
    if platform == "win32":
        norm = ntpath.normpath(target)
        if '"' in norm:
            raise ValueError("path cannot contain quotes")
        return f'explorer.exe "{norm}"'
    if not (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY")):
        raise NoFileManager(Both("This computer has no graphical session to open the folder in.",
                                 "这台电脑没有桌面会话，无法打开文件夹。"))
    opener = (which or shutil.which)("xdg-open")
    if opener is None:
        raise NoFileManager(Both("Opening a folder on Linux needs xdg-open (the xdg-utils package).",
                                 "在 Linux 上打开文件夹需要 xdg-open（xdg-utils 软件包）。"))
    return [opener, target]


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
