"""What runs on agy's own sign-in, and a pick of agy's account that it holds back.

After yetone/magpie ``internal/provider/agy_pick.go``, the running checks of
``agy_auto.go`` (``agyProcKind``, ``agyRunningNow``, ``agyQuitFirst``), the
ACP-server end of ``agy_acp.go`` (``agyOwnAcp``, ``agyAcpIdle``,
``agyEndIdleAcp``) and ``internal/agent/agy_app.go`` (``agyAppQuit``) (MIT
License, Copyright (c) yetone).

A switch writes the keyring entry agy and the Antigravity app read. One
already running keeps the account it read at start, and renews that
account's token about five minutes before it runs out, writing it back into
the same entry: the switch would be undone within the hour. So a switch is
made only while no agy and no Antigravity app runs on agy's own sign-in
(:func:`quit_first`); an agy with ``SSH_CONNECTION`` in its environment keeps
its sign-in in a file under its HOME and doesn't count.

A pick the user made that something running holds back is not refused but
made for them (:func:`switch_how`), and never cuts a turn short:

* agy's ACP servers that an editor keeps running between messages (Orca's
  ``agy acp``), idle, on the user's own folder and with their log there, are
  ended and the switch made; the editor starts them again;
* the Antigravity app running alone, no conversation written to for
  :data:`QUIET_BEFORE_QUIT`, is quit as its own Quit does, agy is switched,
  and the app is opened again on the new account. An app still open after
  the quit (it may be asking something in its window) is left open;
* anything else (a turn under way, agy itself, an app that didn't quit)
  keeps the pick, which a background look makes once that has finished,
  every :data:`WAIT_EVERY`. A newer pick replaces it; one that can't be made
  any more (signed out, Only switch agy's sign-in turned off) is dropped.
"""
from __future__ import annotations

import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.host._platform.language import explained, tr

from .agy_accounts import SwitchRefused, TurnUnderWay

_log = logging.getLogger(__name__)

#: How often a pick waiting for agy to end looks again (magpie ``agyWaitEvery``).
WAIT_EVERY = 10.0
#: How long no conversation may have been written to before the Antigravity
#: app is quit for a switch: longer than a turn's window, as a model thinking
#: between two steps writes nothing (magpie ``agyQuietBeforeQuit``).
QUIET_BEFORE_QUIT = 120.0
#: How long an ended ACP server is waited for (magpie ``agyAcpGone``).
ACP_GONE = 10.0
#: How long the Antigravity app has to quit, and to come back on Windows.
APP_QUIT_WAIT = 30.0
APP_BACK_WAIT = 20.0


class NoEnv(Exception):
    """This system doesn't tell a process's environment."""


@dataclass
class Proc:
    pid: int
    ppid: int
    args: str


class Running(SwitchRefused):
    """What runs on agy's own sign-in now (magpie ``AgyRunning``): the
    Antigravity app, and agy CLIs by pid; ``acp`` those of them that are agy's
    ACP server on the user's own folder. As a refusal it names them to quit."""

    def __init__(self, app: bool = False, pids: Optional[list[int]] = None, acp: Optional[list[int]] = None) -> None:
        self.app = app
        self.pids = list(pids or [])
        self.acp = list(acp or [])
        super().__init__(self._said(), zh=self._said_zh())

    def none(self) -> bool:
        return not self.app and not self.pids

    def names(self, say: Callable[[str, str], str] = lambda en, _zh: en) -> list[str]:
        out = [say("the Antigravity app", "Antigravity 应用")] if self.app else []
        out += [say(f"agy (pid {pid})", f"agy（PID {pid}）") for pid in self.pids]
        return out

    def _said(self) -> str:
        return (f"quit {', '.join(self.names())} first: while it runs it keeps the account it started on, and "
                "writes it back over a switch; nothing was changed")

    def _said_zh(self) -> str:
        return (f"请先退出 {'、'.join(self.names(lambda _en, zh: zh))}：它在运行时一直使用启动时的账号，"
                "并会把该账号写回，覆盖切换结果；未作更改")


class Unlisted(SwitchRefused):
    """A switch refused because the processes couldn't be listed: whether agy runs is unknown."""


# Listing the processes (magpie proc.Family, proc.EnvOf)

def _family() -> list[Proc]:
    if sys.platform == "win32":
        from . import winproc
        return [Proc(p.pid, p.parent, p.cmd) for p in winproc.listed("agy.exe", "Antigravity.exe")]
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,args="], capture_output=True, text=True, timeout=30).stdout
    found = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            found.append(Proc(int(parts[0]), int(parts[1]), parts[2] if len(parts) > 2 else ""))
    return found


def _env_of(pid: int, name: str) -> dict[str, str]:
    if sys.platform == "win32":
        raise NoEnv("Windows doesn't tell a process's environment")
    if sys.platform.startswith("linux"):
        raw = Path(f"/proc/{pid}/environ").read_bytes()
        for item in raw.split(b"\0"):
            key, _, value = item.decode("utf-8", "replace").partition("=")
            if key == name:
                return {name: value}
        return {}
    out = subprocess.run(["ps", "eww", "-o", "command=", "-p", str(pid)],
                         capture_output=True, text=True, timeout=10).stdout
    found = re.search(r"(?:^|\s)" + re.escape(name) + r"=(\S*)", out)
    return {name: found.group(1)} if found else {}


#: How agy's processes are listed and their environment read; a test stands in for them.
family: Callable[[], list[Proc]] = _family
env_of: Callable[[int, str], dict[str, str]] = _env_of


def command(args: str) -> tuple[str, str, str]:
    """A command line's program, lowercased with forward slashes, the program's own name, and the rest."""
    exe, rest = args, ""
    if exe.startswith('"'):
        end = exe.find('"', 1)
        if end >= 0:
            exe, rest = exe[1:end], exe[end + 1:]
    elif " " in exe:
        exe, rest = exe.split(" ", 1)
        rest = " " + rest
    low = exe.replace("\\", "/").lower()
    return low, low.rsplit("/", 1)[-1], rest


def proc_kind(args: str) -> str:
    """``"agy"`` for the agy CLI, ``"app"`` for the Antigravity app's main
    process, ``""`` for anything else: its helpers (``--type=…``) and the
    language server it ships end with it, and agy's own updater (``agy
    --bg-updater``), which never reads or writes the sign-in."""
    low, base, rest = command(args)
    if base in ("agy", "agy.exe"):
        if any(word == "--bg-updater" or word.startswith("--bg-updater=") for word in rest.split()):
            return ""
        return "agy"
    if "--type=" in rest:
        return ""
    if ("/antigravity.app/contents/macos/" in low or base == "antigravity.exe" and "/antigravity/" in low
            or base == "antigravity" and "/antigravity/" in low):
        return "app"
    return ""


def own_acp(args: str) -> bool:
    """``args`` is agy's ACP server on agy's own folder: agy with ``acp`` its
    first word that isn't a flag, and no folder of its own (``--gemini-dir``,
    ``--app-data-dir``: T3 Code's)."""
    if proc_kind(args) != "agy":
        return False
    sub = ""
    for word in command(args)[2].split():
        flag = word.replace("_", "-")
        if flag.startswith(("--gemini-dir", "--app-data-dir")):
            return False
        if not sub and not word.startswith("-"):
            sub = word
    return sub == "acp"


def running_now() -> Running:
    """What runs on agy's own sign-in now. An agy whose environment can't be
    read is counted: it may be on the keyring. ``OSError`` when the processes
    can't be listed."""
    try:
        procs = family()
    except (OSError, subprocess.SubprocessError) as exc:
        raise OSError(str(exc)) from exc
    me = os.getpid()
    app, pids, acp = False, [], []
    for proc in procs:
        if proc.pid == me:
            continue
        kind = proc_kind(proc.args)
        if kind == "app":
            app = True
        elif kind == "agy":
            try:
                if env_of(proc.pid, "SSH_CONNECTION").get("SSH_CONNECTION"):
                    continue  # its sign-in is in a file under its HOME
            except (NoEnv, OSError, subprocess.SubprocessError):
                pass
            pids.append(proc.pid)
            if own_acp(proc.args):
                acp.append(proc.pid)
    return Running(app, pids, acp)


def quit_first() -> None:
    """A switch's refusal while something runs on agy's sign-in
    (:class:`Running`); a listing that fails is unknown, and refused
    (:class:`Unlisted`)."""
    try:
        found = running_now()
    except OSError as exc:
        raise Unlisted(f"OpenProgram couldn't tell whether agy or the Antigravity app is running ({exc}); nothing "
                       "was changed",
                       zh=f"OpenProgram 无法判断 agy 或 Antigravity 应用是否在运行（{exc}）；未作更改") from exc
    if not found.none():
        raise found


# agy's idle ACP servers (magpie agyAcpIdle, agyEndIdleAcp)

def _acp_end(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15, check=True)
    else:
        os.kill(pid, signal.SIGTERM)


#: Ends an ACP server (its children with it on Windows); a test stands in.
acp_end: Callable[[int], None] = _acp_end


def acp_idle(found: Running) -> bool:
    """``found`` is ACP servers of agy's own alone, beside the app at most,
    each with its log in the user's folder (``acp-server-<time>-<pid>.log``),
    and no conversation written to within :data:`QUIET_BEFORE_QUIT`: ending
    them cuts no turn short."""
    from .agy_accounts import turn_within
    if not found.pids or len(found.acp) != len(found.pids):
        return False
    if turn_within(QUIET_BEFORE_QUIT):
        return False
    try:
        names = [entry.name for entry in (Path.home() / ".gemini" / "antigravity-cli" / "log").iterdir()]
    except OSError:
        return False
    return all(any(name.startswith("acp-server-") and name.endswith(f"-{pid}.log") for name in names)
               for pid in found.acp)


def end_idle_acp(found: Running, to: str) -> bool:
    """End ``found``'s ACP servers for the switch to ``to`` when they are idle,
    and answer once they are gone: True for the switch to be tried again."""
    if not acp_idle(found):
        return False
    for pid in found.acp:
        try:
            acp_end(pid)
        except (OSError, subprocess.SubprocessError) as exc:
            _log.info("agy: ending agy's idle ACP server (pid %d) for the switch to %s: %s", pid, to, exc)
            return False
    _log.info("agy: ended agy's idle ACP server (pid %s) for the switch to %s; the editor that runs it starts it "
              "again on %s for its next message", ", ".join(map(str, found.acp)), to, to)
    deadline = time.monotonic() + ACP_GONE
    while True:
        try:
            now = running_now()
            if not any(pid in now.pids for pid in found.acp):
                return True
        except OSError:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


# Quitting the Antigravity app around a switch (magpie agyAppQuit)

def _mac_quit() -> Callable[[], None]:
    from .antigravity import APP
    from .running import POLL, app_procs, find_app, list_running
    run = find_app(APP, fresh=True)
    if run is None or run.bundle is None:  # quit meanwhile: nothing to quit, nor to open again
        return lambda: None
    done = subprocess.run(["osascript", "-e", f'tell application id "{APP.bundle_id}" to quit'],
                          capture_output=True, timeout=30)
    if done.returncode != 0:
        raise explained(OSError("the Antigravity app didn't take the request to quit"), "Antigravity 应用没有接受退出请求")
    pattern = re.escape(str(run.bundle) + "/Contents/")
    deadline = time.monotonic() + APP_QUIT_WAIT
    while app_procs(list_running(pattern), str(run.exe)):
        if time.monotonic() > deadline:
            raise explained(OSError("the Antigravity app is still open; it may be asking something in its window"),
                            "Antigravity 应用仍在运行，可能在窗口中等待回答")
        time.sleep(POLL)
    bundle = run.bundle

    def reopen() -> None:
        subprocess.run(["open", str(bundle)], capture_output=True, timeout=30, check=True)
    return reopen


def _win_app() -> list[Any]:
    from . import running
    spec = running.RESTART_APPS["antigravity"]
    return [p for p in running.win_procs(spec.win_exe)
            if spec.win is not None and spec.win(p.image) and not running.runs_script(p.cmd, p.image)]


def _win_quit() -> Callable[[], None]:
    from . import running
    procs = _win_app()
    if not procs:
        return lambda: None
    mine = {p.pid for p in procs}
    main = min((p for p in procs if p.parent not in mine), key=lambda p: p.start, default=procs[0])
    try:
        running.win_close([p.pid for p in procs])
    except OSError:
        pass
    deadline = time.monotonic() + running.CLOSE_WAIT
    while _win_app():
        if time.monotonic() >= deadline:
            left = _win_app()
            if running.win_shown([p.pid for p in left]):
                raise explained(OSError("the Antigravity app is still open; it may be asking something in its window"),
                                "Antigravity 应用仍在运行，可能在窗口中等待回答")
            # in the tray: its windows closed, the app kept running
            running.win_end(main.pid)
            end = time.monotonic() + running.CLOSE_WAIT
            while _win_app():
                if time.monotonic() >= end:
                    raise explained(OSError("the Antigravity app is still running"), "Antigravity 应用仍在运行")
                time.sleep(running.WIN_POLL)
            break
        time.sleep(running.WIN_POLL)

    def reopen() -> None:
        running.win_launch(main)
        end = time.monotonic() + APP_BACK_WAIT
        while not _win_app():
            if time.monotonic() >= end:
                raise explained(OSError("the Antigravity app didn't open again"), "Antigravity 应用没有重新打开")
            time.sleep(running.WIN_POLL)
    return reopen


def _app_quit_here() -> Optional[Callable[[], Callable[[], None]]]:
    """How the Antigravity app is quit here and opened again; ``None`` where
    there is no app OpenProgram restarts (Linux)."""
    if sys.platform == "darwin":
        return _mac_quit
    if sys.platform == "win32":
        return _win_quit
    return None


#: Quits the Antigravity app as its own Quit does and answers how to open it
#: again (``OSError`` when it stays open); ``None`` where it can't be. A test stands in.
app_quit_here: Callable[[], Optional[Callable[[], Callable[[], None]]]] = _app_quit_here


# The user's pick held back (magpie agy_pick.go)

@dataclass
class Pick:
    """What became of the user's pick of agy's account when something running
    held it back: made around the Antigravity app (``restarted``; ``reopened``
    False when it didn't open again), or ``waiting`` to be made once what runs
    (``app``, ``pids``, ``turn``, ``still_open``) has finished; ``quits`` says
    the app is quit and opened again for it then."""

    to: str
    restarted: bool = False
    reopened: bool = False
    waiting: bool = False
    app: bool = False
    pids: list[int] = field(default_factory=list)
    turn: bool = False
    still_open: bool = False
    quits: bool = False

    def said(self) -> str:
        if self.restarted:
            back = tr("opened it again", "并重新打开了它") if self.reopened else tr("it didn't open again: open it yourself", "但它没有重新打开，请自行打开")
            return tr(f"OpenProgram quit the idle Antigravity app, signed agy in to {self.to} and {back}.",
                      f"OpenProgram 退出了空闲的 Antigravity 应用，让 agy 登录 {self.to}，{back}。")
        what = ([tr("the turn under way", "正在进行的一轮")] if self.turn else []) + Running(self.app, self.pids).names(tr)
        held = tr(", ", "、").join(what) or tr("what runs on agy's sign-in", "使用 agy 登录的程序")
        then = tr(" (the Antigravity app is quit and opened again then)",
                  "（届时会退出并重新打开 Antigravity 应用）") if self.quits and self.app else ""
        return tr(f"OpenProgram signs agy in to {self.to} once {held} has finished{then}.",
                  f"等{held}结束后，OpenProgram 会让 agy 登录 {self.to}{then}。")


_pending: dict[str, Any] = {"to": "", "running": Running(), "turn": False, "picked": False}
_pending_lock = threading.Lock()
_retry_lock = threading.Lock()
_wake = threading.Event()
_loop: dict[str, Optional[threading.Thread]] = {"thread": None}


def _switch(user: str) -> None:
    from .agy_accounts import switch
    switch(user)


def _busy(err: Exception) -> tuple[Optional[Running], bool, bool]:
    if isinstance(err, Running):
        return err, False, True
    if isinstance(err, TurnUnderWay):
        return None, True, True
    return None, False, False


def switch_how(user: str) -> Optional[Pick]:
    """Switch agy to ``user`` for the user's pick: one held back by what runs
    is made around the Antigravity app or kept for later, and the answer says
    which; ``None`` for a switch made as asked. :class:`SwitchRefused` for any
    other refusal."""
    try:
        _switch(user)
        return None
    except SwitchRefused as held:
        return _held(user, held)


def _held(user: str, err: SwitchRefused) -> Optional[Pick]:
    found, turn, busy = _busy(err)
    if not busy:
        raise err
    if found is not None and end_idle_acp(found, user):
        try:
            _switch(user)
            return None
        except SwitchRefused as again:
            found, turn, busy = _busy(again)
            if not busy:
                raise
    quit_here = app_quit_here()
    if found is not None and found.app and not found.pids and quit_here is not None:
        pick, failed, done = _around_app(user, quit_here)
        if done:
            if failed is not None:
                raise failed
            return pick
        if pick is not None:  # asked to quit, and still open
            return _hold(user, found, False, True)
        # written to within the quiet time: a turn, for the app
        from .agy_accounts import turn_within
        turn = bool(turn_within(QUIET_BEFORE_QUIT))
    if found is None:
        try:
            found = running_now()
        except OSError:
            found = Running()
    return _hold(user, found, turn, False)


def _around_app(user: str, quit_here: Callable[[], Callable[[], None]]
                ) -> tuple[Optional[Pick], Optional[SwitchRefused], bool]:
    """Quit the idle Antigravity app, switch agy to ``user`` and open the app
    again. ``done`` False when it wasn't done: the app wasn't idle long enough,
    or it stayed open (a pick then), or something else came to run on agy's
    sign-in meanwhile; the pick is then held."""
    from .agy_accounts import turn_within
    if turn_within(QUIET_BEFORE_QUIT):
        return None, None, False
    try:
        reopen = quit_here()
    except (OSError, subprocess.SubprocessError) as exc:
        _log.info("agy: the Antigravity app didn't quit for the switch to %s: %s", user, exc)
        return Pick(to=user, still_open=True), None, False
    failed: Optional[SwitchRefused] = None
    try:
        _switch(user)
    except SwitchRefused as exc:
        failed = exc
    reopened = True
    try:
        reopen()
    except (OSError, subprocess.SubprocessError) as exc:
        reopened = False
        _log.info("agy: opening the Antigravity app again: %s", exc)
    if failed is not None:
        if _busy(failed)[2]:
            return None, None, False
        return None, failed, True
    _log.info("agy: quit the idle Antigravity app, signed agy in to %s and opened the app again", user)
    return Pick(to=user, restarted=True, reopened=reopened), None, True


def _hold(user: str, found: Running, turn: bool, still_open: bool) -> Pick:
    from .agy_accounts import by_act
    if by_act():
        # made later it would reach macOS' keychain, and may put its prompt up, with nobody asking
        what = (["the turn under way"] if turn else []) + found.names()
        raise SwitchRefused(f"agy stays on the account it has while {', '.join(what) or 'agy runs'} goes on: pick "
                            f"{user} again once that has finished",
                            zh=(f"{'、'.join((['正在进行的一轮'] if turn else []) + found.names(lambda _en, zh: zh)) or 'agy'}结束之前，"
                                f"agy 仍使用现在的账号：请在结束后再次选择 {user}"))
    with _pending_lock:
        if not _pending["picked"] or _pending["to"].lower() != user.lower():
            what = (["the turn under way"] if turn else []) + found.names()
            _log.info("agy: the switch to %s waits for %s; OpenProgram makes it then", user, ", ".join(what))
        _pending.update(to=user, running=found, turn=turn, picked=True)
    _wake.set()
    _keep_looking()
    return Pick(to=user, waiting=True, app=found.app, pids=list(found.pids), turn=turn, still_open=still_open,
                quits=app_quit_here() is not None)


def waiting() -> Optional[Pick]:
    """The pick held now, ``None`` for none."""
    with _pending_lock:
        if not _pending["picked"]:
            return None
        found = _pending["running"]
        return Pick(to=_pending["to"], waiting=True, app=found.app, pids=list(found.pids), turn=_pending["turn"],
                    quits=app_quit_here() is not None)


def pick_done() -> None:
    """Forget a held pick: made, replaced by a switch made, or one that can't be made any more."""
    with _pending_lock:
        _pending.update(to="", running=Running(), turn=False, picked=False)


def _keep_looking() -> None:
    """Look for the held pick every :data:`WAIT_EVERY`, and at once when woken,
    until it is made or dropped."""
    with _pending_lock:
        thread = _loop["thread"]
        if thread is not None and thread.is_alive():
            return

        def loop() -> None:
            while True:
                _wake.wait(WAIT_EVERY)
                _wake.clear()
                try:
                    retry()
                except Exception:  # noqa: BLE001 - a look that failed is tried again
                    _log.exception("agy: looking at the switch held for later")
                with _pending_lock:
                    if not _pending["picked"]:
                        _loop["thread"] = None
                        return
        _loop["thread"] = threading.Thread(target=loop, name="agy-pick", daemon=True)
        _loop["thread"].start()


def retry() -> None:
    """Make the held pick once nothing holds it back. The processes and
    conversations are looked at first, so the keyring isn't read every
    :data:`WAIT_EVERY` while agy runs."""
    from .agy_accounts import BUSY_WINDOW, switch_only, turn_within
    with _retry_lock:
        with _pending_lock:
            to, picked = _pending["to"], _pending["picked"]
        if not picked:
            return
        if not switch_only():
            _log.info("agy: the switch to %s is dropped: Only switch agy's sign-in is off", to)
            pick_done()
            return
        try:
            found = running_now()
        except OSError:
            return  # unknown: the next look
        turn = bool(turn_within(QUIET_BEFORE_QUIT if found.app else BUSY_WINDOW))
        acp = not turn and acp_idle(found)
        if found.pids and not acp or turn or found.app and app_quit_here() is None:
            with _pending_lock:
                if _pending["picked"] and _pending["to"].lower() == to.lower():
                    _pending.update(running=found, turn=turn)
            return
        try:
            _switch(to)
        except SwitchRefused as exc:
            try:
                pick = _held(to, exc)
            except SwitchRefused as dropped:
                _log.info("agy: the switch to %s is dropped: %s", to, dropped)
                pick_done()
                return
            if pick is None or pick.restarted:
                pick_done()
            return
        pick_done()
        _log.info("agy: signed in to %s, as picked, now that nothing runs on its sign-in", to)
