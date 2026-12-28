"""SSH backend — ``ssh <target> "..."`` per call.

Uses the system ``ssh`` client with ``BatchMode=yes`` so password
prompts don't dead-lock the agent loop. The caller is expected to
have set up key-based auth ahead of time.

Calls share one multiplexed connection per target (``ControlMaster``),
so the many small reads and writes a file tool makes don't each pay a
full handshake. ``workdir`` is where commands start when the caller
gives no cwd: the machine's remote folder. Windows' OpenSSH client
has no connection sharing, so there every call opens its own connection.

On Windows a long command is written to the client's stdin
(``base.long_command``): the recoverable-delete prelude alone is longer than
the argument Git's ``ssh`` passes on whole.

``sshd`` hands a command to the account's login shell. What the agent or the person
runs is meant for that shell; OpenProgram's own scripts are written for a POSIX ``sh``
and run in one (``_sh_client``), since ``zsh`` splits no unquoted variable and ends at a
pattern that matches no file.

The remote side speaks UTF-8 whatever this machine's code page is, and the
client never opens a console window of its own.
"""
from __future__ import annotations

import os
import shlex
import subprocess

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.host.backend.base import (
    Backend, RunResult, decode_maybe, long_command, run_client, running_on, spawned_on, start_feed, write_script,
)
from openprogram.host._platform.process_ownership import no_window_creation_flags


def _control_dir() -> str | None:
    try:
        from openprogram.state.paths import get_state_dir
        path = os.path.join(str(get_state_dir()), "ssh")
        os.makedirs(path, mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
        return path
    except Exception:
        return None


def client() -> list[str]:
    """The ``ssh`` to start. Tests put a stand-in here."""
    return ["ssh"]


class SshBackend(Backend):
    backend_id = "ssh"

    def __init__(self, target: str, workdir: str = "") -> None:
        if not target:
            raise RuntimeError(
                "ssh backend: no SSH target. Add an SSH machine in "
                "Settings > Devices or with `openprogram machines add <id> ssh target=...`."
            )
        self.target = target
        self.workdir = workdir

    def _options(self) -> list[str]:
        opts = [
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=20",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
        ]
        control = _control_dir()
        if control and os.name != "nt":
            # %C hashes host/port/user, which keeps the socket path short
            # enough for the 104-byte sun_path limit on macOS.
            opts += ["-o", "ControlMaster=auto",
                     "-o", f"ControlPath={control}/%C",
                     "-o", "ControlPersist=300"]
        return opts

    def _remote_command(self, command: str, cwd: str | None) -> str:
        start = cwd or self.workdir
        if not start:
            return command
        # A leading ~ must reach the remote shell unquoted to expand in POSIX sh/bash and zsh.
        if start == "~":
            quoted = "~"
        elif start.startswith("~/"):
            quoted = "~/" + shlex.quote(start[2:])
        else:
            quoted = shlex.quote(start)
        return f"cd {quoted} && {command}"

    def _agent_command(self, command: str, cwd: str | None) -> str:
        """The remote command line; while agent work is bound, deletions in
        it go to the host's own trash (``host.sandbox.remote_delete``)."""
        from openprogram.host.sandbox import remote_delete
        return remote_delete.wrap(self._remote_command(command, cwd), remote_delete.SSH_TRASH_BASE,
                                  origin={"machine": self.machine_id or self.target})

    def _sh_client(self, command: str, *options: str) -> tuple[list[str], bytes | None]:
        """``long_command`` for a script of OpenProgram's own, which a POSIX ``sh`` there runs."""
        from openprogram.host.backend.program import reading_shell
        client_argv = [*client(), *self._options(), *options, self.target]
        argv, script = long_command([*client_argv, f"exec sh -c {shlex.quote(command)}"])
        if script is None:
            return argv, None
        script = command.encode("utf-8")
        return [*client_argv, f"exec sh -c {shlex.quote(reading_shell(script))}"], script

    def _ssh_argv(self, command: str, cwd: str | None = None) -> list[str]:
        return [*client(), *self._options(), self.target, self._agent_command(command, cwd)]

    def run(self, command: str, timeout: float,
            cwd: str | None = None) -> RunResult:
        with running_on(self.machine_id):
            return self._run(command, timeout, cwd)

    def _run(self, command: str, timeout: float, cwd: str | None) -> RunResult:
        try:
            proc = run_client(
                *long_command(self._ssh_argv(command, cwd)),
                timeout=timeout,
                creationflags=no_window_creation_flags(),
            )
            return RunResult(proc.returncode, proc.stdout, proc.stderr)
        except subprocess.TimeoutExpired as e:
            return RunResult(
                exit_code=-1,
                stdout=decode_maybe(e.stdout),
                stderr=decode_maybe(e.stderr),
                timed_out=True,
            )
        except FileNotFoundError:
            return RunResult(
                exit_code=127,
                stdout="",
                stderr="ssh CLI not on PATH — install OpenSSH or pick "
                       "another environment.",
            )

    def run_bytes(self, command: str, *, data: bytes | None = None,
                  timeout: float = 60.0) -> tuple[int, bytes, bytes]:
        """Run ``command`` in a POSIX ``sh`` there with raw bytes in and out.

        File tools use this to move file contents without any text
        decoding on the way. Returns ``(exit_code, stdout, stderr)``;
        exit code 255 means ssh itself failed (connection, auth).
        """
        with running_on(self.machine_id):
            return self._run_bytes(command, data, timeout)

    def _run_bytes(self, command: str, data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
        argv, script = self._sh_client(command)
        try:
            proc = subprocess.run(
                argv,
                input=(script or b"") + (data or b""),
                capture_output=True,
                timeout=timeout,
                creationflags=no_window_creation_flags(),
            )
            return proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired:
            return -1, b"", f"ssh timed out after {timeout:.0f}s".encode()
        except FileNotFoundError:
            return 127, b"", b"ssh CLI not on PATH"

    def feed(self, command: str) -> subprocess.Popen:
        # A connection of its own (-S none, ControlMaster=no) so keepalive options
        # take effect and detect a dead host within a minute instead of being
        # ignored by an existing ControlMaster.
        argv, script = self._sh_client(
            command,
            "-S", "none",
            "-o", "ControlMaster=no",
            "-o", "ConnectTimeout=20",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
        )
        try:
            return start_feed(self.machine_id, argv, script, creationflags=no_window_creation_flags())
        except FileNotFoundError as exc:
            raise RuntimeError("ssh CLI not on PATH") from exc

    def program_client(self, command: str) -> tuple[list[str], dict[str, str] | None]:
        # A connection of its own (``-S none``) that finds out within a minute that the host is gone:
        # the shared one never asks, and a program that says nothing would be waited for.
        return [*client(), "-T", "-S", "none", "-o", "ControlMaster=no", "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=20",
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                self.target, f"exec sh -c {shlex.quote(command)}"], None

    def marked(self, command: str) -> tuple[str, dict | None]:
        from openprogram.host.backend.program import marked_command
        run, end = marked_command(command)
        argv, script = self._sh_client(end, "-T")
        return run, {"args": argv, "creationflags": no_window_creation_flags(),
                     **({"_stdin": script.decode("utf-8")} if script is not None else {})}

    def spawn_spec(self, command: str, cwd: str | None = None) -> dict:
        argv, script = long_command([*client(), "-T", *self._options(), self.target,
                                     self._agent_command(command, cwd)])
        spec = {"args": argv, "creationflags": no_window_creation_flags()}
        if script is not None:
            spec["_stdin"] = script.decode("utf-8")
        return spec

    def spawn(self, command: str,
              cwd: str | None = None) -> subprocess.Popen:
        # -T disables pseudo-tty allocation so our PIPEs stay clean
        # line streams. Process output is captured via the remote ssh
        # client streaming stdout back over the same socket.
        spec = self.spawn_spec(command, cwd=cwd)
        script = spec.pop("_stdin", None)
        return write_script(spawned_on(self.machine_id, subprocess.Popen(
            **spec,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )), script)
