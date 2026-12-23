"""A command's process group: its members, when the last one ends, and the
leader of a command with a terminal.

A group's number stays taken while its leader has not been reaped, so a signal
to it reaches nobody else. Without a terminal the command's own shell is the
leader: the supervisor starts it, waits with :func:`leader_ended` and
:func:`_wait_until_alone`, neither of which reaps it, and reads its exit code
last. Commands that deliberately create another session are outside this group.

A command with a terminal needs a leader that makes a new pseudo-terminal its
controlling terminal with this group in the foreground, so input arrives raw
and Ctrl-C (``\x03``) interrupts the whole group. That leader is this file run
as a program of its own; it has no runtime or configuration dependencies.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time


def _log():
    # Loaded only when something is said: every command's supervisor imports this file.
    import logging

    return logging.getLogger(__name__)


#: Where the operating system cannot hold a member until it exits (a Linux
#: kernel before pidfds), the group is listed again after this long.
FALLBACK_LOOK_SECONDS = 0.1


def _other_members(proc_root="/proc", session=False):
    """Whether a live process other than this leader is still in its group."""
    return bool(_members(proc_root, session))


def _macos_members(leader):
    """The live members of ``leader``'s group from the kernel's own list, or
    ``None`` where it cannot be read. ``ps`` reads every process of the
    computer for the same answer, about 30 ms of processor time a command."""
    if sys.platform != "darwin":
        return None
    try:
        import ctypes

        libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        size = 256
        while True:
            ctypes.set_errno(0)
            pids = (ctypes.c_int * size)()
            count = libproc.proc_listpids(2, ctypes.c_uint32(leader), pids, ctypes.sizeof(pids)) // 4  # PROC_PGRP_ONLY
            if count <= 0 and ctypes.get_errno():
                return None  # it answers 0 for a failure too; that is no empty group
            if count < size:
                break
            size *= 4
        members = []
        for pid in pids[:count]:
            # struct proc_bsdshortinfo: pid, ppid, pgid, status, ...
            info = (ctypes.c_uint32 * 16)()
            # PROC_PIDT_SHORTBSDINFO; 5 is a zombie, and one that is gone has none.
            if pid != leader and libproc.proc_pidinfo(pid, 13, ctypes.c_uint64(0), info, 64) == 64 and info[3] != 5:
                members.append(pid)
        return members
    except (OSError, AttributeError):
        return None


def leader_ended(pid):
    """Block until ``pid``, a child of this process, has ended, without reaping it.

    ``False`` where the system offers no such wait (macOS has ``waitid`` in
    Python 3.13 and later; before that its kernel queue tells the same).
    """
    if hasattr(os, "waitid"):
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
        return True
    wait, held = _hold([pid])
    if wait is None:
        return False
    try:
        while held:
            held -= wait(None)
    finally:
        wait.close()
    return True


def can_follow():
    """Whether :func:`leader_ended` works here."""
    import select

    return hasattr(os, "waitid") or hasattr(select, "KQ_FILTER_PROC") or hasattr(os, "pidfd_open")


def _members(proc_root="/proc", session=False, leader=None):
    """The live processes other than the leader still in its group.

    The leader is this process unless ``leader`` names another.

    With ``session`` the scope is this leader's session instead: it also
    counts processes that moved to a group of their own (a job started under
    job control, a child that called setpgid) and still share the terminal.
    The leader started the session, so its pid is both ids.
    """
    if os.path.isdir(os.path.join(proc_root, "self")):
        # Linux: the kernel's table, so an image without ps (slim Debian,
        # Alpine without procps) still runs commands.
        return _members_from_proc(proc_root, session, leader)
    me = leader or os.getpid()
    if not session and (found := _macos_members(me)) is not None:
        return found
    # ps itself runs in our group; exclude it after collecting its snapshot.
    inspector = subprocess.Popen(["ps", "-axo", "pid=,pgid=,stat="],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    output, _ = inspector.communicate(timeout=3)
    if inspector.returncode:
        raise RuntimeError("process group inspection failed")
    members = []
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 3 or fields[2].startswith("Z"):
            continue
        pid = int(fields[0])
        if pid in {me, inspector.pid}:
            continue
        if session:
            # macOS ps shows no session id; ask the kernel per process.
            try:
                if os.getsid(pid) == me:
                    members.append(pid)
            except OSError:
                pass  # exited since the snapshot
        elif int(fields[1]) == me:
            members.append(pid)
    return members


def _members_from_proc(proc_root, session=False, leader=None):
    me = leader or os.getpid()
    members = []
    for name in os.listdir(proc_root):
        if not name.isdigit() or int(name) == me:
            continue
        try:
            with open(os.path.join(proc_root, name, "stat"), "rb") as stream:
                # comm may hold spaces or ')'; after its last ')' come
                # state, ppid, pgrp, session, ...
                fields = stream.read().rsplit(b")", 1)[-1].split()
        except OSError:
            continue  # exited between the listing and the read
        column = 3 if session else 2
        if len(fields) > column and fields[column] == str(me).encode() and fields[0] not in (b"Z", b"X"):
            members.append(int(name))
    return members


def _hold(pids):
    """Ask the operating system to tell when each of ``pids`` exits.

    Returns ``(wait, held)``: ``wait(timeout)`` blocks until a held process
    exits or ``timeout`` passes (``None``: no limit) and returns the pids
    that exited; ``held`` are the pids still running when held. ``wait`` is
    ``None`` where nothing can be held here (no kqueue, no pidfd).
    """
    import select

    if hasattr(select, "kqueue") and hasattr(select, "KQ_FILTER_PROC"):
        queue = select.kqueue()
        held = set()
        for pid in pids:
            try:
                queue.control([select.kevent(pid, select.KQ_FILTER_PROC,
                                             select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                             select.KQ_NOTE_EXIT)], 0)
                held.add(pid)
            except ProcessLookupError:
                pass  # already gone
            except OSError:
                queue.close()
                return None, set(pids)

        def wait(timeout):
            return {event.ident for event in queue.control(None, 64, timeout)}

        wait.close = queue.close
        return wait, held
    if hasattr(os, "pidfd_open"):
        poller = select.poll()
        fds = {}
        for pid in pids:
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
            except OSError:
                for fd in fds:
                    os.close(fd)
                return None, set(pids)
            fds[fd] = pid
            poller.register(fd, select.POLLIN)

        def wait(timeout):
            ended = set()
            for fd, _mask in poller.poll(None if timeout is None else timeout * 1000):
                ended.add(fds.pop(fd))
                poller.unregister(fd)
                os.close(fd)
            return ended

        def close():
            for fd in fds:
                os.close(fd)

        wait.close = close
        return wait, set(fds.values())
    return None, set(pids)


def _wait_until_alone(session=False, deadline=None, *, members=None, hold=None):
    """Block until no other process is left in this leader's group (its
    session with ``session``), or ``deadline`` (``time.monotonic()``) passes;
    whether it is alone.

    The members are listed, each is held by the operating system (kqueue
    ``NOTE_EXIT``, a pidfd), the list is read once more so a pid that ended
    and was reused before it was held is not waited on, and the wait lasts
    until every held one has exited. Then the group is listed again: a
    member may have started another before it ended.
    """
    members = members or (lambda: _members(session=session))
    hold = hold or _hold
    while True:
        pids = members()
        if not pids:
            return True
        if deadline is not None and time.monotonic() >= deadline:
            return False
        wait, held = hold(pids)
        if wait is None:
            time.sleep(FALLBACK_LOOK_SECONDS if deadline is None
                       else min(FALLBACK_LOOK_SECONDS, max(0.0, deadline - time.monotonic())))
            continue
        try:
            held &= set(members())
            while held:
                timeout = None if deadline is None else deadline - time.monotonic()
                if timeout is not None and timeout <= 0:
                    return False
                held -= wait(timeout)
        finally:
            wait.close()


def _write_all(target, chunk):
    offset = 0
    while offset < len(chunk):
        offset += os.write(target, chunk[offset:])


def _pump(source, target):
    try:
        while chunk := os.read(source, 8192):
            _write_all(target, chunk)
    except OSError:
        pass  # EIO once every terminal descriptor of the command is closed


def _pump_terminal(master, target, finished):
    """Copy the terminal's output until it ends or the group is gone.

    Linux reports EIO once the command's last terminal descriptor closes.
    macOS does not while this leader holds the terminal as its controlling
    terminal, and that reference is what keeps the last bytes readable: a
    macOS terminal whose slave side is fully closed discards unread output.
    So once ``finished`` is readable no process can write any more, and the
    pump drains what is queued without waiting and stops. The leader makes
    it readable only after every other process of its session is gone, or
    after the session's stragglers have had the same two seconds to write
    that the join below always allowed.
    """
    import select

    try:
        while True:
            ready, _, _ = select.select([master, finished], [], [])
            if master in ready:
                chunk = os.read(master, 8192)
                if not chunk:
                    return
                _write_all(target, chunk)
            elif finished in ready:
                while select.select([master], [], [], 0)[0]:
                    chunk = os.read(master, 8192)
                    if not chunk:
                        return
                    _write_all(target, chunk)
                return
    except OSError:
        pass  # EIO once every terminal descriptor of the command is closed


def resize_pty_fd(fd: int, rows: int, cols: int, *, pid: int | None = None) -> None:
    """Update the window size on PTY ``fd`` and deliver SIGWINCH to ``pid`` if provided."""
    import fcntl
    import struct
    import termios

    r = int(rows)
    c = int(cols)
    if not (1 <= r <= 500 and 1 <= c <= 1000):
        raise ValueError("rows must be 1..500 and cols 1..1000")
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", r, c, 0, 0))
    if pid is not None and pid > 0:
        try:
            os.killpg(os.getpgid(pid), signal.SIGWINCH)
        except OSError:
            try:
                os.kill(pid, signal.SIGWINCH)
            except OSError:
                _log().debug("SIGWINCH skipped for pid %s", pid, exc_info=True)


def _spawn_in_terminal(launch, pending_input):
    import pty

    master, slave = pty.openpty()
    ctl_fd = launch.pop("_ctl_fd", None)
    init_rows = int(launch.pop("_rows", 30) or 30)
    init_cols = int(launch.pop("_cols", 120) or 120)
    resize_pty_fd(slave, init_rows, init_cols)
    import fcntl
    import termios
    # This leader started a session of its own and has no controlling
    # terminal yet; its group becomes the terminal's foreground group.
    fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
    os.tcsetpgrp(slave, os.getpgrp())
    env = dict(launch.pop("env", None) or os.environ)
    env.setdefault("TERM", "xterm-256color")
    try:
        proc = subprocess.Popen(**launch, env=env, stdin=slave, stdout=slave, stderr=slave)
    except Exception:
        for fd in (slave, master):
            try:
                os.close(fd)
            except OSError:
                _log().debug("fd close failed on spawn error", exc_info=True)
        if isinstance(ctl_fd, int) and ctl_fd >= 0:
            try:
                os.close(ctl_fd)
            except OSError:
                _log().debug("ctl_fd close failed on spawn error", exc_info=True)
        raise
    os.close(slave)
    if isinstance(ctl_fd, int) and ctl_fd >= 0:
        def _watch_ctl(ctrl_fd: int) -> None:
            try:
                with os.fdopen(ctrl_fd, "r", encoding="utf-8", errors="replace") as stream:
                    for raw in stream:
                        line = raw.strip()
                        if not line:
                            continue
                        try:
                            cmd = json.loads(line)
                            if isinstance(cmd, dict) and cmd.get("op") == "resize":
                                alive_pid = proc.pid if proc.poll() is None else None
                                resize_pty_fd(
                                    master,
                                    int(cmd["rows"]),
                                    int(cmd["cols"]),
                                    pid=alive_pid,
                                )
                        except Exception:
                            _log().debug("pty control command ignored", exc_info=True)
            except OSError:
                _log().debug("pty control channel closed", exc_info=True)

        threading.Thread(target=_watch_ctl, args=(ctl_fd,), daemon=True).start()
    finished, group_gone = os.pipe()
    output = threading.Thread(target=_pump_terminal,
                              args=(master, sys.stdout.fileno(), finished), daemon=True)
    output.start()

    def forward_input():
        if pending_input:
            os.write(master, pending_input)
        _pump(sys.stdin.fileno(), master)

    threading.Thread(target=forward_input, daemon=True).start()
    return proc, output, group_gone


def main():
    # A caught signal is reset by exec in the backend child; unlike SIG_IGN,
    # this does not accidentally make the launched command ignore SIGTERM.
    signal.signal(signal.SIGTERM, lambda *_: None)
    signal.signal(signal.SIGINT, lambda *_: None)
    try:
        # Use raw pipe I/O throughout: a daemon holding a buffered stdin
        # lock would abort the interpreter when the managed group finishes.
        frame = bytearray()
        while b"\n" not in frame:
            chunk = os.read(sys.stdin.fileno(), 8192)
            if not chunk:
                raise EOFError("missing process launch frame")
            frame.extend(chunk)
        header, _, pending_input = bytes(frame).partition(b"\n")
        launch = json.loads(header)
        output = None
        if launch.pop("_tty", False):
            proc, output, group_gone = _spawn_in_terminal(launch, pending_input)
        else:
            proc = subprocess.Popen(**launch, stdin=subprocess.DEVNULL)
        code = proc.wait()
        _wait_until_alone()
        if output is not None:
            # A job in another group of this session (``set -m``, setpgid)
            # still holds the terminal and may write; the pump keeps reading
            # while one is alive, up to the bound the output always had.
            _wait_until_alone(session=True, deadline=time.monotonic() + 2)
            # Nothing is left to write: the pump drains the queue and stops.
            os.close(group_gone)
            output.join(timeout=2)
        return code if code >= 0 else 128 - code
    except BaseException as exc:
        _log().error("process group failed: %s", type(exc).__name__)
        # Losing the group owner must not silently detach live descendants.
        os.killpg(os.getpid(), signal.SIGKILL)
        return 1


if __name__ == "__main__":
    sys.exit(main())
