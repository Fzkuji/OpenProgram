"""Whether an agent's desktop app runs on what it read before the last change,
and restarting it.

After yetone/magpie ``internal/agent/apprestart.go``,
``apprestart_windows.go``, ``running_darwin.go``, ``running_other.go``,
``runninglately.go`` and ``agent.go``'s ``Running`` (MIT License, Copyright
(c) yetone). An app that reads its config only as it starts keeps the old
settings until it is restarted. While one of :data:`RESTART_APPS` runs on
what it read before OpenProgram's last change to its files (a connect, or a
disconnect), its row offers a Restart (:func:`app_behind`). A Restart is the
click asking for it:

* on macOS the app is asked to quit as its own Quit does, every process of
  its bundle waited for, and opened again; one still open after the wait (it
  may be asking something in its window) is left, never forced;
* on Windows its windows are asked to close; one that closed them all and
  still runs has gone to the tray (Electron apps do), and one still showing a
  window after the wait may be asking something: either is ended with its
  tree, then opened again as it was started (a packaged app by its model id,
  Squirrel's Claude through the stub that starts its newest version).

A process of the app's executable that runs a script on it as Node (an
Electron app's detached daemon or sidecar, WorkBuddy's) is no copy of the
app (:func:`runs_script`): it outlives a quit by design.

Whether a command runs (:func:`any_running`) can't be asked on Windows, so
there anything may run: every caller is the advice an agent needs after a
change ("restart Codex"), which a Windows answering no would drop silently.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.host._platform.language import tr

from .base import App, app_bundles

#: How long a listing of running processes is reused (magpie ``runningFor``).
RUNNING_FOR = 3.0
#: How long a Mac app has to quit after it is asked to (magpie ``appQuitWait``).
QUIT_WAIT = 30.0
POLL = 0.5
#: Windows: how long an app still showing a window has to close by itself
#: before it is ended, how long it has to come back, how long one whose
#: windows have all closed has to end before it counts as in the tray, and
#: how often it is looked at (magpie ``appCloseWait``, ``appBackWait``,
#: ``appTrayGrace``, ``appPoll``).
CLOSE_WAIT = 10.0
BACK_WAIT = 20.0
TRAY_GRACE = 1.0
WIN_POLL = 0.2

_lately: dict[str, tuple[float, list[tuple[float, str]]]] = {}
_lately_lock = threading.Lock()
_restarting: dict[str, threading.Lock] = {}


def _elapsed(text: str) -> Optional[float]:
    """``ps``'s etime (``[[dd-]hh:]mm:ss``) in seconds."""
    days = 0
    if "-" in text:
        head, text = text.split("-", 1)
        if not head.isdigit():
            return None
        days = int(head)
    parts = text.split(":")
    if not all(p.isdigit() for p in parts) or not 1 <= len(parts) <= 3:
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return days * 86400 + seconds


_libc: Any = None


def _started(pid: int) -> Optional[float]:
    """When process ``pid`` started, from the kernel (macOS ``sysctl``
    ``kern.proc.pid``: ``kinfo_proc``'s ``p_starttime`` at its start, its
    ``p_pid`` at 40); ``None`` once it is gone. Raises ``OSError`` where
    sysctl can't be called."""
    global _libc
    import ctypes
    import struct
    if _libc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 4)(1, 14, 1, pid)  # CTL_KERN, KERN_PROC, KERN_PROC_PID
    buf = ctypes.create_string_buffer(648)    # sizeof(struct kinfo_proc)
    size = ctypes.c_size_t(len(buf))
    if _libc.sysctl(mib, 4, buf, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
        raise OSError(ctypes.get_errno(), "sysctl kern.proc.pid")
    if size.value < 44:
        return None
    seconds, micros = struct.unpack_from("qi", buf.raw, 0)
    if struct.unpack_from("i", buf.raw, 40)[0] != pid:
        return None
    return seconds + micros / 1e6


def _list_now(pattern: str) -> list[tuple[float, str]]:
    """``(seconds up, command line)`` of each process a ``pgrep -f`` pattern
    matches, as they are now. On macOS each start comes from the kernel and
    ``ps`` isn't run: on a busy Mac ``ps -p`` over many processes took
    seconds where pgrep takes milliseconds (here, over 24 claude processes:
    pgrep and ps 43 ms, pgrep alone 24 ms, a sysctl 13 µs)."""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["pgrep", "-lf", pattern], capture_output=True, text=True, timeout=10).stdout
            now = time.time()
            found = []
            try:
                for line in out.strip().splitlines():
                    pid, _, command = line.strip().partition(" ")
                    if not pid.isdigit():
                        continue
                    start = _started(int(pid))
                    if start is None or start <= 0 or start > now:
                        continue  # gone since pgrep listed it
                    found.append((now - start, command.strip()))
                return found
            except (OSError, AttributeError, ValueError):
                pass  # no sysctl to be had: ps below
        pids = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, timeout=10).stdout.split()
        if not pids:
            return []
        out = subprocess.run(["ps", "-o", "etime=,command=", "-p", ",".join(pids)],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    found = []
    for line in out.strip().splitlines():
        etime, _, command = line.strip().partition(" ")
        up = _elapsed(etime)
        if up is not None:
            found.append((up, command.strip()))
    return found


def list_running(pattern: str) -> list[tuple[float, str]]:
    """``(seconds up, command line)`` of each process a ``pgrep -f`` pattern
    matches now; what it finds replaces what :func:`running` kept."""
    if sys.platform == "win32":
        return []
    found = _list_now(pattern)
    with _lately_lock:
        _lately[pattern] = (time.monotonic(), [(time.time() - up, cmd) for up, cmd in found])
    return found


def running(pattern: str) -> list[tuple[float, str]]:
    """:func:`list_running` as it was up to :data:`RUNNING_FOR` ago."""
    with _lately_lock:
        kept = _lately.get(pattern)
    if kept and time.monotonic() - kept[0] < RUNNING_FOR:
        now = time.time()
        return [(now - started, cmd) for started, cmd in kept[1]]
    return list_running(pattern)


def any_running(*patterns: str) -> bool:
    """A process matching any pattern runs; on Windows, which can't be asked,
    anything may (magpie ``Running``)."""
    if sys.platform == "win32":
        return len(patterns) > 0
    return any(running(pattern) for pattern in patterns)


# What is the app's own process (magpie runsScript, appProcs)

def runs_script(cmd: str, exe: str = "") -> bool:
    """Whether a process of an app's executable ``exe`` runs a script on it
    as Node (ELECTRON_RUN_AS_NODE), which is no copy of the app: its command
    line names a .js, .cjs or .mjs file, or its first argument that is no
    flag is a file's absolute path (WorkBuddy's daemon, sidecar and
    prewarmed CLIs). Electron's own processes name no script: the main one
    runs bare, with flags, or with a link it was opened with; its helpers
    with flags and, on Windows, /prefetch:N. ``exe`` may be ``""``: the
    command line's first word is taken for it. A command line that can't be
    read (``""``) is the app's."""
    cmd = (cmd or "").strip()
    for word in cmd.split():
        word = word.strip("\"'").lower()
        if word.endswith((".js", ".cjs", ".mjs")):
            return True
    # the arguments: the command line past the executable, which a Mac's may
    # show with spaces in its path, and Windows' in quotes
    if exe and cmd[:len(exe) + 2].lower() == f'"{exe}"'.lower():
        rest = cmd[len(exe) + 2:]
    elif exe and cmd[:len(exe)].lower() == exe.lower():
        rest = cmd[len(exe):]
    elif cmd.startswith('"'):
        end = cmd.find('"', 1)
        rest = cmd[end + 1:] if end >= 0 else ""
    else:
        rest = cmd.partition(" ")[2]
    for word in rest.split():
        word = word.strip("\"'")
        if word.startswith("-"):
            continue
        return abs_arg(word)
    return False


def abs_arg(word: str) -> bool:
    """An argument is an absolute file path on either system (``/…``,
    ``C:\\…``, ``C:/…``, ``\\\\server\\…``); never Windows' ``/prefetch:N``."""
    if word.startswith("/prefetch:"):
        return False
    if word.startswith("/") or word.startswith("\\\\"):
        return True
    return len(word) >= 3 and word[1] == ":" and word[2] in "\\/" and word[0].isascii() and word[0].isalpha()


def app_procs(found: list[tuple[float, str]], exe: str) -> list[tuple[float, str]]:
    """The processes of ``found`` that are the app's own, not a script run on it."""
    return [(up, cmd) for up, cmd in found if not runs_script(cmd, exe)]


# Which apps a row restarts (magpie restartApps)

def _win_base(image: str, name: str) -> bool:
    return re.split(r"[\\/]", image)[-1].lower() == name.lower()


def _win_has(image: str, part: str) -> bool:
    return part.lower() in image.lower()


@dataclass(frozen=True)
class Restartable:
    """How an agent's app is found running on Windows: its executable's name,
    and a test of a process's image path that says it is the app's. On macOS
    it is the agent's :attr:`Agent.app` bundle; an app with no ``win`` has no
    Restart on Windows."""

    win_exe: str = ""
    win: Optional[Callable[[str], bool]] = None


#: The agents whose desktop app their row restarts, by id. Claude Desktop on
#: Windows is claude.exe from Squirrel's %LOCALAPPDATA%\AnthropicClaude (a
#: stub beside app-<version>\claude.exe) or its MSIX, never Claude Code's
#: claude.exe elsewhere; Antigravity's per-user
#: Programs\antigravity\Antigravity.exe. ``codex-app`` is the Codex app's own
#: reopen after its error page (``codex_app.relaunch_app``, magpie
#: codex_app.go), on macOS only.
RESTART_APPS: dict[str, Restartable] = {
    "claude_desktop": Restartable("claude.exe", lambda image: _win_base(image, "claude.exe") and (
        _win_has(image, "\\AnthropicClaude\\") or _win_has(image, "\\WindowsApps\\Claude_")
        or _win_has(image, "\\WindowsApps\\AnthropicPBC.Claude_"))),
    "antigravity": Restartable("Antigravity.exe", lambda image: _win_base(image, "Antigravity.exe")
                               and _win_has(image, "\\antigravity\\")),
    "codex-app": Restartable(),
    # the Codex app on the codex row: its reopen ends only a stale app-server
    "codex": Restartable(),
}


def _quit_done(agent: Any) -> None:
    """What runs once the agent's app has quit and before it opens again
    (magpie ``appQuitDone``): for the Codex app its projects carried to its
    other accounts while it can't write over them
    (``codex_app.app_quit_done``). A failure is logged; the app still opens."""
    import logging
    from ..codex import app as codex_app
    try:
        codex_app.app_quit_done(agent.id)
    except Exception:  # noqa: BLE001 - a failure must not keep the app from opening
        logging.getLogger(__name__).exception("after-quit of %s", agent.id)


# Windows' processes (magpie winProc); the Win32 calls are winproc.py's

@dataclass
class WinProc:
    """A process running on Windows: its id, its parent's, its image's full
    path, its command line (``""`` when it can't be read), when it started,
    and its AppUserModelID when it is a packaged (Store or MSIX) app's."""

    pid: int
    parent: int
    image: str
    cmd: str = ""
    start: float = 0.0
    aumid: str = ""


def _win_procs(exe: str) -> list[WinProc]:
    from . import winproc
    return winproc.procs(exe)


def _win_close(pids: list[int]) -> None:
    from . import winproc
    winproc.close(pids)


def _win_shown(pids: list[int]) -> bool:
    from . import winproc
    return winproc.shown(pids)


def _win_end(pid: int) -> None:
    from . import winproc
    winproc.end(pid)


def _win_launch(main: WinProc) -> None:
    from . import winproc
    winproc.launch(*launch_target(main))


#: The Windows part of a restart; tests give their own. ``win_procs`` lists
#: the processes named exe, ``win_close`` asks pids to close as their
#: windows' close does, ``win_shown`` says whether any of pids still shows a
#: window (True when it can't tell), ``win_end`` ends a pid with its tree,
#: ``win_launch`` opens what a restart opens again.
win_procs: Callable[[str], list[WinProc]] = _win_procs
win_close: Callable[[list[int]], None] = _win_close
win_shown: Callable[[list[int]], bool] = _win_shown
win_end: Callable[[int], None] = _win_end
win_launch: Callable[[WinProc], None] = _win_launch


def launch_target(main: WinProc) -> tuple[str, str]:
    """``(file, arguments)`` that opens the app ``main`` was again: a packaged
    app by its AppUserModelID through the shell, as its Start menu tile does;
    Squirrel's Claude through the stub beside its app-<version> folders, which
    starts the newest; anything else by its image."""
    if main.aumid:
        return "explorer.exe", "shell:AppsFolder\\" + main.aumid
    image = main.image
    parts = re.split(r"[\\/]", image)
    if len(parts) >= 3 and parts[-2].lower().startswith("app-"):
        sep = "\\" if "\\" in image else "/"
        stub = sep.join(parts[:-2] + [parts[-1]])
        if os.path.isfile(stub):
            return stub, ""
    return image, ""


@dataclass
class AppRun:
    """An agent's app as it runs here: when its oldest process started, and
    on macOS its bundle and the bundle's main executable, on Windows its
    processes and the one the rest hang off."""

    bundle: Optional[Path]
    exe: Optional[Path]
    since: float
    procs: list[WinProc] = field(default_factory=list)
    main: Optional[WinProc] = None


def _executable(bundle: Path) -> Optional[Path]:
    from .desktop_apps import bundle_info
    info = bundle_info(bundle)
    name = (info or {}).get("exe")
    return bundle / "Contents" / "MacOS" / name if name else None


def find_app(app: App, *, fresh: bool = False) -> Optional[AppRun]:
    """The app running now from one of its bundles (macOS), a script run on
    its executable aside."""
    for bundle in app_bundles(app):
        exe = _executable(bundle)
        if exe is None:
            continue
        pattern = "^" + re.escape(str(exe)) + "( |$)"
        found = list_running(pattern) if fresh else running(pattern)
        if app.instance is not None:
            found = [(seconds, cmd) for seconds, cmd in found if app.instance(cmd)]
        found = app_procs(found, str(exe))
        if found:
            up = max(seconds for seconds, _ in found)
            return AppRun(bundle, exe, time.time() - up)
    return None


def app_pids(agent_id: str) -> list[int]:
    """The main processes of every copy of an agent's desktop app running now (its builds, and one on
    a folder of its own too): while there is one, its files are its to write. Raises ``OSError`` or
    ``subprocess.SubprocessError`` where that can't be told."""
    if agent_id == "claude_desktop":
        from .claude_desktop import APP
        apps: tuple[App, ...] = (APP,)
    else:
        from .desktop_apps import apps_of
        apps = apps_of(agent_id)
    if sys.platform == "win32":
        spec = RESTART_APPS.get(agent_id)
        found = win_procs(spec.win_exe) if spec is not None and spec.win is not None else [
            proc for app in apps if app.win for proc in win_procs(app.win.rpartition("/")[2])]
        return [proc.pid for proc in found
                if (spec is None or spec.win is None or spec.win(proc.image)) and not runs_script(proc.cmd, proc.image)]
    if sys.platform == "darwin":
        programs = [str(exe) for app in apps for bundle in app_bundles(app) if (exe := _executable(bundle)) is not None]
    else:
        programs = [f"{folder}/{app.linux_exe}" for app in apps if app.linux_exe for folder in app.linux_dirs]
    pids = []
    for program in programs:
        # macOS leaves out what this process was started from, unless ``-a`` asks for it.
        out = subprocess.run(["pgrep", "-alf" if sys.platform == "darwin" else "-af", "^" + re.escape(program) + "( |$)"],
                             capture_output=True, text=True, timeout=10)
        if out.returncode > 1:      # 1: none runs; above it, pgrep itself failed
            raise subprocess.SubprocessError(out.stderr.strip() or "pgrep failed")
        for line in out.stdout.splitlines():
            pid, _, command = line.strip().partition(" ")
            if pid.isdigit() and " --type=" not in command and not runs_script(command, program):
                pids.append(int(pid))
    return pids


def _find(agent: Any, *, fresh: bool = False) -> Optional[AppRun]:
    """The agent's app running here, if it is one :data:`RESTART_APPS` names."""
    spec = RESTART_APPS.get(agent.id)
    if spec is None:
        return None
    if sys.platform == "win32":
        if spec.win is None:
            return None
        procs = [p for p in win_procs(spec.win_exe) if spec.win(p.image) and not runs_script(p.cmd, p.image)]
        if not procs:
            return None
        mine = {p.pid for p in procs}
        # the main process is the one whose parent isn't the app's: Electron's helpers hang off it
        main, top = procs[0], False
        for p in procs:
            if p.parent not in mine and (not top or p.start < main.start):
                main, top = p, True
        return AppRun(None, None, min(p.start for p in procs), procs, main)
    if sys.platform != "darwin" or getattr(agent, "app", None) is None:
        return None
    return find_app(agent.app, fresh=fresh)


def app_behind(agent: Any, changed_at: Optional[float]) -> Optional[AppRun]:
    """The agent's app when it runs here on what it read before ``changed_at``
    (OpenProgram's last connect or disconnect of it)."""
    if not changed_at:
        return None
    run = _find(agent)
    if run is None or not run.since < changed_at - 1:
        return None
    return run


def restart_app(agent: Any, changed_at: Optional[float]) -> str:
    """Quit the agent's app and open it again.

    ``""`` when it was restarted, else why not, in words for the row."""
    if agent.id not in RESTART_APPS:
        return tr(f"OpenProgram doesn't restart {agent.name} on this computer.", f"OpenProgram 不能在这台电脑上重启 {agent.name}。")
    lock = _restarting.setdefault(agent.id, threading.Lock())
    with lock:
        run = app_behind(agent, changed_at)
        if run is None:
            return tr(f"{agent.name} isn't running on the old settings any more.", f"{agent.name} 已不再使用旧设置运行。")
        if run.bundle is None:
            return _restart_win(agent, run)
        if agent.app.reopen is not None:
            said = agent.app.reopen(run)
            if said is not None:
                return said
        try:
            subprocess.run(["osascript", "-e", f'tell application id "{agent.app.bundle_id}" to quit'],
                           capture_output=True, timeout=30, check=True)
        except (OSError, subprocess.SubprocessError):
            return tr(f"OpenProgram couldn't ask {agent.name} to quit. Quit it yourself, then open it again.",
                      f"OpenProgram 无法让 {agent.name} 退出。请自行退出，然后重新打开。")
        pattern = re.escape(str(run.bundle) + "/Contents/")
        deadline = time.monotonic() + QUIT_WAIT
        # a script run on its executable may outlive it by design
        while app_procs(list_running(pattern), str(run.exe)):
            if time.monotonic() > deadline:
                return tr(f"{agent.name} is still open; it may be asking something in its window. "
                          "Answer it there, or quit it, then open it again.",
                          f"{agent.name} 仍在运行，可能在窗口中等待你回答。请在那里回答，或退出它，然后重新打开。")
            time.sleep(POLL)
        _quit_done(agent)
        try:
            subprocess.run(["open", str(run.bundle)], capture_output=True, timeout=30, check=True)
        except (OSError, subprocess.SubprocessError):
            return tr(f"{agent.name} quit, but didn't open again. Open it yourself.", f"{agent.name} 已退出，但没有重新打开。请自行打开。")
        return ""


def _restart_win(agent: Any, run: AppRun) -> str:
    """Ask the app's windows to close, end it when it stays (in the tray, or
    past :data:`CLOSE_WAIT`), open it again and wait for it."""
    try:
        win_close([p.pid for p in run.procs])
    except OSError:
        pass
    if not _wait_closed(agent, CLOSE_WAIT):
        try:
            win_end(run.main.pid)
            ended = _wait_gone(agent, CLOSE_WAIT)
        except OSError:
            ended = False
        if not ended:
            return tr(f"{agent.name} is still running. Quit it, then open it again.", f"{agent.name} 仍在运行。请退出它，然后重新打开。")
    _quit_done(agent)
    try:
        win_launch(run.main)
    except OSError:
        return tr(f"{agent.name} quit, but didn't open again. Open it yourself.", f"{agent.name} 已退出，但没有重新打开。请自行打开。")
    deadline = time.monotonic() + BACK_WAIT
    while True:
        if _find(agent, fresh=True) is not None:
            return ""
        if time.monotonic() >= deadline:
            return tr(f"{agent.name} quit, but didn't open again. Open it yourself.", f"{agent.name} 已退出，但没有重新打开。请自行打开。")
        time.sleep(WIN_POLL)


def _wait_closed(agent: Any, limit: float) -> bool:
    """Wait, after its windows were asked to close, until the app no longer
    runs: True when it ended by itself. One that closed every window and
    still runs after :data:`TRAY_GRACE` has gone to the tray, which no waiting
    ends, so it is False then; ``limit`` is for one still showing a window,
    which may be asking something."""
    start = time.monotonic()
    end = start + limit
    while True:
        run = _find(agent, fresh=True)
        if run is None:
            return True
        now = time.monotonic()
        if now >= end:
            return False
        if now - start >= TRAY_GRACE and not win_shown([p.pid for p in run.procs]):
            return False
        time.sleep(WIN_POLL)


def _wait_gone(agent: Any, limit: float) -> bool:
    end = time.monotonic() + limit
    while True:
        if _find(agent, fresh=True) is None:
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(WIN_POLL)
