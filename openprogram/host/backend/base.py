"""Backend ABC + shared RunResult type."""
from __future__ import annotations

import abc
import contextlib
import os
import subprocess
import threading
import time
import weakref
from dataclasses import dataclass
from typing import Any


@dataclass
class RunResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    sandbox_error: str | None = None
    sandbox_path: str | None = None
    sandbox_rule: str | None = None


def decode_maybe(x) -> str:
    """Normalize bytes/None/str into a safe str for RunResult fields."""
    if x is None:
        return ""
    if isinstance(x, bytes):
        return x.decode(errors="replace")
    return x


#: A longer command goes to the client's stdin on Windows.
_WINDOWS_ARGUMENT_BYTES = 4000


def long_command(argv: list[str]) -> tuple[list[str], bytes | None]:
    """``(argv, script)`` for a client whose last argument is a command for a
    remote POSIX shell: how to start it, and what to write to its stdin first.

    Windows starts no process whose command line is longer than 32,767
    characters, and the ``ssh`` that comes with Git cuts an argument after
    about 8,000. A long command is therefore written to the client's stdin
    there, and the argument has the remote shell read exactly that many bytes
    and run them, so whatever follows is still the command's own input.
    Elsewhere the command is the argument.
    """
    if os.name != "nt":
        return argv, None
    script = argv[-1].encode("utf-8")
    if len(script) <= _WINDOWS_ARGUMENT_BYTES:
        return argv, None
    return [*argv[:-1], f'eval "$(dd bs=1 count={len(script)} 2>/dev/null)"'], script


def run_client(argv: list[str], script: bytes | None, **options) -> subprocess.CompletedProcess[str]:
    """Run a remote client to its end and return its output as UTF-8 text;
    ``script`` is what :func:`long_command` puts on its stdin."""
    if script is None:
        return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", **options)
    # Text mode would write each line end as CRLF, and the count is of bytes.
    proc = subprocess.run(argv, input=script, capture_output=True, **options)
    out, err = (stream.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
                for stream in (proc.stdout, proc.stderr))
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def write_script(proc: subprocess.Popen, script: str | None) -> subprocess.Popen:
    """Write a spawned client's ``_stdin`` before its caller writes to it."""
    if script is not None:
        try:
            # Past the text layer, which would write each line end as CRLF.
            proc.stdin.buffer.write(script.encode("utf-8"))
            proc.stdin.buffer.flush()
        except OSError:
            pass  # the client ended first; its exit says why
    return proc


def start_feed(machine_id: str, argv: list[str], script: bytes | None, **options) -> subprocess.Popen:
    """The client of :meth:`Backend.feed`, counted on its machine, after ``script`` (:func:`long_command`)."""
    proc = spawned_on(machine_id, subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options))
    if script is not None:
        try:
            proc.stdin.write(script)
            proc.stdin.flush()
        except OSError:
            pass  # the client ended first; its exit says why
    return proc


# Commands running now, per machine id, so a machine switched off or removed lets them finish before its
# instances go. Spawned processes count while they live.
_running: dict[str, int] = {}
_spawned: dict[str, "weakref.WeakSet[subprocess.Popen]"] = {}
_idle = threading.Condition()


@contextlib.contextmanager
def running_on(machine_id: str):
    """Count one command on ``machine_id`` while it runs; "" (this computer) is not counted."""
    if not machine_id:
        yield
        return
    with _idle:
        _running[machine_id] = _running.get(machine_id, 0) + 1
    try:
        yield
    finally:
        with _idle:
            left = _running.get(machine_id, 1) - 1
            if left:
                _running[machine_id] = left
            else:
                _running.pop(machine_id, None)
            _idle.notify_all()


def spawned_on(machine_id: str, proc: subprocess.Popen) -> subprocess.Popen:
    """Count a spawned process on ``machine_id`` until it exits."""
    if machine_id:
        with _idle:
            _spawned.setdefault(machine_id, weakref.WeakSet()).add(proc)
    return proc


def _busy(machine_id: str) -> tuple[bool, bool]:
    """Whether commands run on the machine, and whether one of them is a spawned process."""
    alive = [proc for proc in _spawned.get(machine_id, ()) if proc.poll() is None]
    if not alive:
        _spawned.pop(machine_id, None)
    return bool(_running.get(machine_id)) or bool(alive), bool(alive)


def wait_idle(machine_id: str, timeout: float) -> bool:
    """Wait until no command runs on ``machine_id``; False when ``timeout`` seconds passed first."""
    deadline = time.monotonic() + timeout
    with _idle:
        while True:
            busy, spawned = _busy(machine_id)
            if not busy:
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            # A spawned process ends without telling; look again shortly.
            _idle.wait(min(left, 0.5) if spawned else left)


class Backend(abc.ABC):
    backend_id: str = ""
    # The machine commands run on, when it is not this computer: they are counted while they run.
    machine_id: str = ""
    # The longest command ``run`` lets finish, in seconds, where the machine itself sets a limit.
    max_run_seconds: float | None = None
    # The bytes one command answers best, where the output of ``feed`` comes only when the command has
    # ended; 0 where it comes as it is written.
    answer_bytes: int = 0

    @property
    def spawns(self) -> bool:
        """Whether a command can outlive the call that started it; without that only ``run`` works."""
        return type(self).spawn_spec is not Backend.spawn_spec

    def host_folder(self, folder: str | None) -> str | None:
        """The folder of this computer that a command started in ``folder`` works in.

        ``None`` for a machine that keeps its own files: nothing a command does there changes files here.
        """
        return None

    @abc.abstractmethod
    def run(self, command: str, timeout: float,
            cwd: str | None = None) -> RunResult:
        """Execute ``command`` and return the full result.

        Implementations MUST:
          * honour ``timeout`` (seconds); set ``timed_out=True`` instead
            of raising when it fires
          * return partial stdout/stderr even on timeout when available
          * never raise from normal execution paths — return a RunResult
            with exit_code != 0 and an informative stderr instead, so
            the calling tool doesn't surface raw exceptions to the LLM
        """

    def marked(self, command: str) -> tuple[str, dict | None]:
        """What to run for ``command`` so that a stop can reach it, and the launch (as
        :meth:`spawn_spec` gives one) that ends it on its machine; None where ending the
        started process ends the command."""
        return command, None

    def spawn_spec(self, command: str, cwd: str | None = None) -> dict:
        """Resolve a launch in the caller's backend and sandbox context.

        The serializable Popen arguments can be handed to a durable supervisor.
        They are not persisted, especially the environment. ``_stdin``, where
        present, is text for the process's stdin (:func:`long_command`).
        """
        raise NotImplementedError(f"backend {self.backend_id!r} does not support durable spawn")

    def spawn(self, command: str,
              cwd: str | None = None) -> subprocess.Popen:
        """Start a long-lived process; return the Popen handle.

        Used by the ``process`` tool for interactive sessions that need
        stdin/stdout streaming over time. Default implementation raises
        ``NotImplementedError``; concrete backends override.

        Pipes: stdin=PIPE, stdout=PIPE, stderr=merged (STDOUT) so the
        caller can line-iterate stdout without juggling two streams.
        """
        raise NotImplementedError(
            f"backend {self.backend_id!r} doesn't support spawn() yet"
        )

    def feed(self, command: str) -> subprocess.Popen:
        """Start ``command`` as ``run_bytes`` runs one, in a POSIX ``sh`` there, with its standard input open: the caller writes
        raw bytes to it as they arrive. ``RuntimeError`` when the machine cannot be used now."""
        raise NotImplementedError(f"backend {self.backend_id!r} takes no stream of bytes")

    def program_client(self, command: str) -> tuple[list[str], dict[str, str] | None]:
        """``(argv, environment)`` of the client that runs ``command`` in a POSIX ``sh`` on the
        machine and carries its three streams (``host.backend.program``); no environment is this
        process's own. ``RuntimeError`` when the machine cannot be used now."""
        raise NotImplementedError(f"backend {self.backend_id!r} does not carry a program's streams")

    def snapshot(self, name: str | None = None) -> dict[str, Any]:
        """Capture an immutable filesystem snapshot of this sandbox backend."""
        raise NotImplementedError(
            f"backend {self.backend_id!r} does not support snapshot()"
        )

    def fork(self, snapshot_id: str | None = None, *, name: str | None = None) -> "Backend":
        """Create an isolated copy-on-write sandbox forked from ``snapshot_id``."""
        raise NotImplementedError(
            f"backend {self.backend_id!r} does not support fork()"
        )

    def pty_stream_spec(
        self,
        command: str = "/bin/sh",
        *,
        cols: int = 120,
        rows: int = 36,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Return interactive PTY attach specification for terminal streaming."""
        raise NotImplementedError(
            f"backend {self.backend_id!r} does not support pty_stream_spec()"
        )

    def diff(self) -> list[dict[str, str]]:
        """List modified, added, and deleted filesystem paths in this sandbox."""
        raise NotImplementedError(
            f"backend {self.backend_id!r} does not support diff()"
        )

    def forward_port(
        self,
        container_port: int,
        host_port: int | None = None,
    ) -> dict[str, Any]:
        """Expose or inspect a forwarded TCP port mapping for a sandbox service."""
        raise NotImplementedError(
            f"backend {self.backend_id!r} does not support forward_port()"
        )
