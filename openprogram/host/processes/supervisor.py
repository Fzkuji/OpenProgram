"""Detached owner of one managed process and its pipes.

Only this process sends signals, using its unreaped Popen child identity. The
worker never signals a PID loaded from SQLite. Launch data arrives through a
private inherited pipe and is not stored on disk; once the record says it
runs, one line on the inherited stdout tells the starter so.

The control loop sleeps until something wakes it, never on a tick:

* the command ending: on POSIX one thread waits for the shell, then for the
  last member of its process group (``group_guard``), and with a terminal
  ``SIGCHLD`` from the group's leader, written to the loop's wake socket by
  ``signal.set_wakeup_fd``; on Windows the job's I/O completion port,
  followed by one thread (``ProcessTreeOwner.watch_members``), its shell's
  exit and the end of its output;
* a stop, interrupt or stdin row: its writer connects to this supervisor's
  doorbell (``channel.Doorbell``) after inserting it;
* a value the person typed into the protected form: it comes over the
  doorbell itself, is typed at once and is stored nowhere; the output pump
  leaves it out of the record where the terminal echoes it;
* a blocked stdin write: the pipe becoming writable (POSIX), or the console
  having taken it (Windows, ``TerminalProcess``);
* the end of a stop's five-second grace, the one deadline.

A supervisor that wakes and finds its record deleted stops its command:
nothing lists it any more, so nobody could. A command with no output sleeps
on, so whoever deletes a live record rings the doorbell after it.

After each write to the record (output, status, an acknowledgement) the
doorbell rings every waiter.

A command without a terminal reads its stdin as closed: the null device. An
open pipe nobody writes to would hold every program that reads to the end of
its input (``cat``, ``sort``, ``rg`` without a path). Its shell leads the
group itself, so no second interpreter is started for it; only a command with
a terminal has ``group_guard`` as its leader. On Windows a backend that sends
its script through stdin (``backend.base.long_command``) has it written there
and the pipe closed, and a command with a terminal has a pseudo console held
here (``TerminalProcess``).

A Windows command ends with its shell and the processes attached to its
console, as a POSIX one ends with its process group. A process that runs
apart from it (``ProcessTreeOwner.console_members``) does not keep it running:
it is counted in the record's ``detached`` and goes on when the command has
ended. A stop before that ends every process the command started.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import select
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time

from . import group_guard
from .channel import READY_LINE, Doorbell
from .output import OutputPump
from .store import ProcessStore, process_identity

#: A stopped command's group has this long after SIGTERM before SIGKILL.
STOP_GRACE_SECONDS = 5.0
#: How long ending a stopped command on another machine may take.
END_THERE_SECONDS = 30.0


def wait_timeout(stopping_at: float | None, killed: bool, now: float) -> float | None:
    """How long the control loop may sleep: until a stop's grace ends, else
    until something wakes it (``None``)."""
    if stopping_at is None or killed:
        return None
    return max(0.0, stopping_at + STOP_GRACE_SECONDS - now)


class _Wake:
    """A socket pair the control loop selects on; writing to it from any
    thread, or a signal through ``set_wakeup_fd``, wakes the loop."""

    def __init__(self) -> None:
        self.read, self.write = socket.socketpair()
        self.read.setblocking(False)
        self.write.setblocking(False)

    def __call__(self) -> None:
        try:
            self.write.send(b"\0")
        except OSError:
            pass  # already woken, or closing

    def drain(self) -> None:
        try:
            while self.read.recv(4096):
                pass
        except OSError:
            pass

    def wait(self, timeout: float) -> None:
        select.select([self.read], [], [], max(0.0, timeout))
        self.drain()

    def close(self) -> None:
        self.read.close()
        self.write.close()


class _ShellGroup:
    """A command whose shell leads its process group.

    The shell is reaped only by :meth:`wait`, after its last child ended:
    until then the group's number cannot be given to another.
    """

    def __init__(self, launch: dict, wake) -> None:
        self.proc = subprocess.Popen(**launch, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, bufsize=0, start_new_session=True)
        self._ended = threading.Event()
        self._wake = wake
        threading.Thread(target=self._follow, daemon=True, name="command-group").start()

    def _follow(self) -> None:
        pid = self.proc.pid
        try:
            group_guard.leader_ended(pid)
            group_guard._wait_until_alone(members=lambda: group_guard._members(leader=pid))
        except Exception:
            # What still runs could not be told: end it, so that nothing goes on unlisted.
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
        self._ended.set()
        self._wake()

    def running(self) -> bool:
        return not self._ended.is_set()

    def wait(self) -> int:
        code = self.proc.wait()
        return code if code >= 0 else 128 - code


def _signal_group(leader: int, number: int) -> None:
    try:
        os.killpg(leader, number)
    except (ProcessLookupError, PermissionError):
        # It ended just now: macOS refuses a signal to a group whose only
        # member has ended and was not reaped yet. Or it runs as another user.
        pass


def write_end(store: ProcessStore, process_id: str, **fields) -> None:
    """Record how the command ended, unless its record was deleted."""
    try:
        store.update(process_id, **fields)
    except KeyError:
        pass


def _announce_ready() -> None:
    """Tell the starter the record runs, then let go of its pipe."""
    try:
        os.write(1, READY_LINE)
    except OSError:
        pass  # the starter is gone; the record says it all
    devnull = os.open(os.devnull, os.O_WRONLY | getattr(os, "O_BINARY", 0))
    os.dup2(devnull, 1)
    os.close(devnull)


def _feed(stream, data: bytes) -> None:
    """Write a command's whole stdin and close it; the command may end first."""
    try:
        with stream:
            view = memoryview(data)
            while view:
                view = view[stream.write(view):]
    except OSError:
        pass


def end_on_machine(launch: dict) -> bool:
    """End a stopped command on the machine it runs on: the end of the client here
    does not reach it. ``launch`` is the one of ``Backend.marked``. Whether the
    machine carried it out."""
    launch = dict(launch)
    script = launch.pop("_stdin", "")
    try:
        return subprocess.run(**launch, input=script.encode("utf-8"), stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=END_THERE_SECONDS).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False  # the machine does not answer; the command ends when it finds its connection gone


def supervise(store_path: str, process_id: str, read_launch) -> None:
    """Run one command to its end. ``read_launch`` gives its launch data; a
    failure of it is recorded as any other."""
    store = ProcessStore(store_path, keep_open=True)
    proc = None
    tree = None
    terminal = None
    group = None
    pump = None
    stop_members = None
    selector = None
    ctl_w = None
    ending = None
    endings: list[threading.Thread] = []
    wake = _Wake()
    bell = Doorbell()
    if os.name == "nt":
        # Windows deletes no folder that is a process's working directory, and
        # this process started in the package's (``processes.start``), which an
        # update removes while commands of the version before still run.
        os.chdir(os.environ.get("SystemRoot") or os.path.abspath(os.sep))

    def blocked_read():
        """Whether a detached Windows program still holds the output pipe."""
        return os.name != "posix" and pump is not None and pump.reading()

    if os.name == "posix":
        # A child's exit interrupts nothing; it writes a byte to the wake
        # socket, which the loop selects on.
        signal.signal(signal.SIGCHLD, lambda *_: None)
        signal.set_wakeup_fd(wake.write.fileno(), warn_on_full_buffer=False)
        # An ignored signal stays ignored through exec: a worker started with
        # ``&`` in a script would have commands that no interrupt reaches.
        for number in (signal.SIGINT, signal.SIGTERM):
            if signal.getsignal(number) == signal.SIG_IGN:
                signal.signal(number, signal.SIG_DFL)
    try:
        launch = read_launch()
        launch.pop("sandboxed", None)
        ending = launch.pop("_end", None)
        expected_scope = launch.pop("_supervisor_scope", None)
        if expected_scope is not None:
            cgroups = Path("/proc/self/cgroup").read_text(encoding="utf-8")
            if not any(expected_scope in line.split(":", 2)[-1].split("/") for line in cgroups.splitlines()):
                raise RuntimeError("managed supervisor is not in its independent systemd scope")
        # The command gets its own process group; stopping the managed shell
        # also stops its ordinary descendants, without signalling the worker.
        if os.name == "posix" and not launch.get("_tty") and group_guard.can_follow():
            launch.pop("_tty", None)
            group = _ShellGroup(launch, wake)
            proc = group.proc
        elif os.name == "posix":
            popen_kwargs: dict = {}
            ctl_r = None
            if launch.get("_tty"):
                ctl_r, ctl_w = os.pipe()
                launch["_ctl_fd"] = ctl_r
                popen_kwargs["pass_fds"] = (ctl_r,)
            try:
                proc = subprocess.Popen(
                    [sys.executable, str(Path(__file__).with_name("group_guard.py"))],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, bufsize=0, start_new_session=True,
                    **popen_kwargs,
                )
            finally:
                if ctl_r is not None:
                    os.close(ctl_r)
            proc.stdin.write((json.dumps(launch) + "\n").encode("utf-8"))
            proc.stdin.flush()
        else:
            from openprogram.host._platform.process_ownership import ProcessTreeOwner
            from openprogram.host._platform.command_shell import environment_without_terminal
            tree = ProcessTreeOwner()
            if launch.pop("_tty", None):
                from openprogram.host._platform.terminal_process import TerminalProcess
                env = dict(launch.get("env") or os.environ)
                env.setdefault("TERM", "xterm-256color")
                # Its console closes below, once no process is attached to it.
                proc = terminal = TerminalProcess(launch["args"], env, cwd=launch.get("cwd"), tree=tree,
                                                  ends_with_program=False)
            else:
                script = launch.pop("_stdin", None)
                launch["env"] = environment_without_terminal(launch.get("env"))
                proc = tree.popen(**launch, stdin=subprocess.DEVNULL if script is None else subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
                if script is not None:
                    stream, proc.stdin = proc.stdin, None
                    threading.Thread(target=_feed, args=(stream, script.encode("utf-8")), daemon=True).start()
            stop_members = tree.watch_members(wake)
            # The job tells of a member's end; whether the shell is the one
            # that ended is read from its handle, which is signalled apart.
            threading.Thread(target=lambda: (proc.wait(), wake()), daemon=True).start()
        store.update(process_id, status="running", pid=proc.pid,
                     pid_identity=process_identity(proc.pid), supervisor_pid=os.getpid(),
                     supervisor_start=process_identity(os.getpid()),
                     notify_port=bell.port, notify_token=bell.token,
                     # The doorbell takes a private value (``channel.type_private``).
                     private_input=terminal is not None or ctl_w is not None)
        _announce_ready()

        def keep(chunk):
            if not store.append_output(process_id, chunk):
                wake()  # the record is gone: the control loop decides
            bell.ring()

        # Only a Windows command's end depends on its output (``console_members``).
        pump = OutputPump((lambda size: terminal.read()) if terminal is not None
                          else (lambda size: os.read(proc.stdout.fileno(), size)), keep,
                          wake if tree is not None else None)
        stopping_at = None
        killed = False
        write_offsets = {}
        handed, taken = set(), set()  # stdin commands given to the terminal, and taken by it
        if proc.stdin is not None:
            os.set_blocking(proc.stdin.fileno(), False)

        def end_there():
            if ending is not None and not endings:
                endings.append(threading.Thread(target=end_on_machine, args=(ending,), daemon=True, name="end-there"))
                endings[0].start()

        def begin_stop():
            nonlocal stopping_at
            end_there()
            if os.name == "posix":
                _signal_group(proc.pid, signal.SIGTERM)
            else:
                tree.terminate_members()
            stopping_at = time.monotonic()

        detached = 0
        look_again = None

        def members_alive():
            """Whether the command still runs. On Windows this also sets how
            many processes run apart from it and when to look again."""
            nonlocal detached, look_again
            if group is not None:
                return group.running()
            if tree is None:
                return proc.poll() is None
            detached, look_again = 0, None
            if tree.active_process_count() == 0:
                return False
            if stopping_at is not None or proc.poll() is None:
                return True
            # A pseudo console's output is open until it is closed below; a
            # process with another console does not write there.
            attached, detached, look_again = tree.console_members(
                proc, output_open=terminal is None and pump.reading())
            return attached > 0

        def apply_commands():
            """Carry out every pending command; whether any was settled or
            the status changed, and whether a POSIX stdin write waits for
            room in the pipe."""
            acted = False
            write_blocked = False
            for command in store.commands(process_id):
                try:
                    if command["kind"] == "stop":
                        if stopping_at is None and members_alive():
                            begin_stop()
                            store.update(process_id, status="stopping")
                    elif command["kind"] == "interrupt":
                        # Ctrl-C for a command without a terminal: SIGINT to its
                        # group. A terminal's Ctrl-C arrives as written input.
                        if stopping_at is None and members_alive():
                            end_there()
                            if os.name == "posix":
                                _signal_group(proc.pid, signal.SIGINT)
                            else:
                                tree.terminate_members()
                    elif command["kind"] == "resize":
                        if ctl_w is None and terminal is None:
                            raise RuntimeError("managed process is not attached to a terminal")
                        payload = json.loads(command["input"] or "{}")
                        rows = int(payload.get("rows", 0))
                        cols = int(payload.get("cols", 0))
                        if not (1 <= rows <= 500 and 1 <= cols <= 1000):
                            raise ValueError("rows must be 1..500 and cols 1..1000")
                        if terminal is not None:
                            terminal.resize(cols, rows)
                        else:
                            os.write(
                                ctl_w,
                                (json.dumps({"op": "resize", "rows": rows, "cols": cols}) + "\n").encode("utf-8"),
                            )
                    elif terminal is not None:
                        if stopping_at is not None:
                            raise RuntimeError("process is stopping")
                        if command["id"] not in handed:
                            handed.add(command["id"])
                            terminal.write(command["input"] or "",
                                           done=lambda key=command["id"]: (taken.add(key), wake()))
                        if command["id"] not in taken:
                            continue
                    else:
                        if proc.stdin is None:
                            raise RuntimeError("stdin is closed")
                        if stopping_at is not None:
                            raise RuntimeError("process is stopping")
                        if write_blocked:
                            continue
                        # Raw bytes, as typed: a line needs its own "\n" or "\r".
                        payload = (command["input"] or "").encode("utf-8")
                        # Keep offsets until the full command is delivered;
                        # retrying the drain never repeats already written bytes.
                        offset = write_offsets.get(command["id"], 0)
                        try:
                            written = os.write(proc.stdin.fileno(), payload[offset:])
                        except BlockingIOError:
                            write_blocked = True
                            continue
                        write_offsets[command["id"]] = offset + written
                        if offset + written < len(payload):
                            write_blocked = True
                            continue
                    write_offsets.pop(command["id"], None)
                    store.acknowledge(command["id"])
                    acted = True
                except Exception as exc:
                    sent = write_offsets.pop(command["id"], 0)
                    store.acknowledge(command["id"], f"{type(exc).__name__}; delivered_bytes={sent}")
                    acted = True
            return acted, write_blocked

        def type_private_values():
            """Type the values brought over the doorbell, each with the Enter key."""
            for conn, value in bell.private_values():
                if stopping_at is not None or write_offsets or (terminal is None and ctl_w is None):
                    bell.answer(conn, False)
                    continue
                pump.hide(value.encode("utf-8"))
                if terminal is not None:
                    terminal.write(value + "\n", done=lambda conn=conn: bell.answer(conn, True))
                    continue
                # The Enter key is a carriage return; the terminal turns it into the
                # end of a line unless the program reads single keys.
                typed = (value + "\r").encode("utf-8")
                try:
                    # Short enough that a pipe takes all of it or, being full, nothing.
                    bell.answer(conn, os.write(proc.stdin.fileno(), typed) == len(typed))
                except OSError:
                    bell.answer(conn, False)

        selector = selectors.DefaultSelector()
        selector.register(wake.read, selectors.EVENT_READ)
        bell.register(selector)
        watching_stdin = False
        while members_alive():
            acted, write_blocked = apply_commands()
            type_private_values()
            # Only a read that worked says so; one that fails raises.
            if stopping_at is None and store.get(process_id) is None:
                begin_stop()
            if acted:
                bell.ring()
            if (stopping_at is not None and not killed
                    and time.monotonic() - stopping_at >= STOP_GRACE_SECONDS and members_alive()):
                if os.name == "posix":
                    _signal_group(proc.pid, signal.SIGKILL)
                else:
                    tree.terminate_members()
                killed = True
            if write_blocked != watching_stdin:
                if write_blocked:
                    selector.register(proc.stdin, selectors.EVENT_WRITE)
                else:
                    selector.unregister(proc.stdin)
                watching_stdin = write_blocked
            timeout = wait_timeout(stopping_at, killed, time.monotonic())
            for key, _events in selector.select(look_again if timeout is None else timeout):
                if key.fileobj is wake.read:
                    wake.drain()
                elif bell.owns(key.fileobj):
                    bell.handle(key.fileobj)
                # A writable stdin needs nothing here: the next pass writes.
        code = proc.wait() if group is None else group.wait()
        if tree is not None:
            tree.release()  # What is left runs apart from the command and goes on.
            tree = None
        if terminal is not None:
            terminal.close()
        # A descendant retaining the pipe must not prevent terminal state;
        # truncation explicitly distinguishes this from complete output.
        if not pump.finish(2):
            write_end(store, process_id, truncated=True)
        write_end(store, process_id, status="stopped" if stopping_at is not None else "exited",
                  exit_code=code, ended_at=time.time(), detached=detached)
        for command in store.commands(process_id):
            store.acknowledge(command["id"], None if command["kind"] == "stop" else "process exited")
        bell.ring()
    except BaseException as exc:
        confirmed_exit = proc is None
        if tree is not None and proc is not None:
            try:
                tree.terminate_members()
                if stop_members is None:
                    stop_members = tree.watch_members(wake)
                deadline = time.monotonic() + STOP_GRACE_SECONDS
                while tree.active_process_count() and time.monotonic() < deadline:
                    wake.wait(deadline - time.monotonic())
                confirmed_exit = tree.active_process_count() == 0
                if confirmed_exit:
                    proc.wait(timeout=1)
                    tree.release()
            except Exception:
                confirmed_exit = False
        elif proc is not None:
            if group is not None or proc.poll() is None:
                if os.name == "posix":
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                else:
                    try:
                        proc.kill()
                    except OSError:
                        pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            confirmed_exit = proc.poll() is not None
        # The system's own words name no path, so nothing private is stored.
        reason = getattr(exc, "strerror", None)
        store.append_output(process_id, (f"\n[supervisor failed: {type(exc).__name__}"
                                         f"{f': {reason}' if reason else ''}]\n").encode("utf-8"))
        write_end(store, process_id, status="failed" if confirmed_exit else "unknown",
                  ended_at=time.time() if confirmed_exit else None,
                  lost_at=None if confirmed_exit else time.time(),
                  exit_code=proc.returncode if proc else None)
        bell.ring()
    finally:
        for thread in endings:
            thread.join(END_THERE_SECONDS + 5)
        if stop_members is not None:
            stop_members()
        if terminal is not None:
            terminal.close()
        if ctl_w is not None:
            try:
                os.close(ctl_w)
            except OSError:
                pass
        if selector is not None:
            try:
                selector.close()
            except OSError:
                pass
        if proc is not None:
            if proc.stdin:
                proc.stdin.close()
            # Closing a pipe waits on Windows for the thread that reads it.
            if proc.stdout and not blocked_read():
                proc.stdout.close()
        if os.name == "posix":
            try:
                signal.set_wakeup_fd(-1)
            except (ValueError, OSError):
                pass
        # Waiters read the connection's end as the supervisor's.
        bell.close()
        wake.close()
        store.release()
        if blocked_read():
            # So does the interpreter's own exit; the record is complete.
            os._exit(0)


def _launch_from_stdin() -> dict:
    launch = json.load(sys.stdin)
    sys.stdin.close()
    return launch


def main() -> None:
    supervise(sys.argv[1], sys.argv[2], _launch_from_stdin)


if __name__ == "__main__":
    main()
