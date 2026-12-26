"""WSL backend — ``wsl.exe --distribution <name> --exec sh -c "..."`` per call.

Commands of a project in a WSL distribution run inside that distribution, as
its default user, and paths are the distribution's own. ``workdir`` is where
commands start when the caller gives no cwd: the machine's folder, else the
user's home.

A command of the agent runs in a login shell (bash where the distribution has
it, else sh), so that programs its profile puts on ``PATH`` are found. The
file tools' reads and writes (``run_bytes``) skip the profile: what a profile
prints would become part of the file.

A long command is written to the client's stdin (``base.long_command``), as
for an SSH host. ``WSL_UTF8`` has ``wsl.exe`` write its own messages as UTF-8
instead of UTF-16. When it cannot start the distribution it exits with -1,
which no Linux program can: that is reported as exit code 255, the code
``ssh`` uses for a failed connection.

The registry is read before each call (``unavailable``): without a
distribution ``wsl.exe`` can wait for its interactive setup.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time

from openprogram.host._platform import environment
from openprogram.host._platform.language import Both
from openprogram.host._platform.process_ownership import no_window_creation_flags
from openprogram.host.backend.base import (
    Backend, RunResult, decode_maybe, long_command, run_client, running_on, spawned_on, start_feed, write_script,
)

#: Exit code of a connection that could not be made, as ``ssh`` reports it.
UNREACHABLE = 255
#: What ``wsl.exe`` exits with when it failed itself: -1, as Windows and Python spell it.
_CLIENT_FAILED = frozenset({-1, 0xFFFFFFFF})
#: Runs ``$1`` in a login shell.
_LOGIN = 'if command -v bash >/dev/null 2>&1; then exec bash -lc "$1"; fi; exec sh -lc "$1"'


def client() -> list[str]:
    """The ``wsl.exe`` to start. Tests put a stand-in here."""
    return [environment._windows_wsl_executable() or "wsl.exe"]


def distributions() -> list[str]:
    """The installed distributions, the default one first."""
    return environment.windows_wsl_distributions()


def _same(a: str, b: str) -> bool:
    return a.casefold() == b.casefold()


def unavailable(distro: str) -> Both | None:
    """Why commands cannot run in ``distro``, or None. Starts nothing."""
    names = distributions()
    if any(_same(distro, name) for name in names):
        return None
    if not names:
        return (Both("WSL has no Linux distribution on this computer.", "这台电脑的 WSL 中没有 Linux 发行版。")
                if sys.platform == "win32"
                else Both("WSL distributions exist on Windows only.", "只有 Windows 上有 WSL 发行版。"))
    return Both(f"WSL has no distribution named {distro!r}; installed: {', '.join(names)}.",
                f"WSL 中没有名为 {distro!r} 的发行版；已安装：{', '.join(names)}。")


def is_running(distro: str) -> bool:
    """Whether ``distro`` runs now. Asking does not start it."""
    try:
        proc = run_client([*client(), "--list", "--running", "--quiet"], None, timeout=20,
                          env=_env(), creationflags=no_window_creation_flags())
    except (OSError, subprocess.SubprocessError):
        return False
    return any(_same(line.strip(), distro) for line in _plain(proc.stdout).splitlines())


#: How a drive is mounted in a distribution, by ``(distribution, drive)``, and when that was asked.
_mounts: dict[tuple[str, str], tuple[str | None, float]] = {}
#: How long a distribution that did not say where a drive is mounted is not asked again.
_ASK_AGAIN_SECONDS = 60.0


def _mount(distro: str, drive: str) -> str | None:
    """Where ``distro`` mounts ``drive`` (``C``), as its ``wslpath`` says: ``/mnt/c``, or below the
    ``[automount] root`` of its ``/etc/wsl.conf``. None when it does not say."""
    key = (distro.casefold(), drive.upper())
    known = _mounts.get(key)
    if known is not None and (known[0] is not None or time.monotonic() - known[1] < _ASK_AGAIN_SECONDS):
        return known[0]
    code, out, _err = WslBackend(distro).run_bytes(f"wslpath -a -u {shlex.quote(drive.upper() + ':' + chr(92))}", timeout=30)
    said = out.decode("utf-8", "replace").strip()
    mount = (said.rstrip("/") or "/") if code == 0 and said.startswith("/") else None
    _mounts[key] = (mount, time.monotonic())
    return mount


def path_there(distro: str, path: str) -> str | None:
    """How ``distro`` names ``path`` when it is spelled the Windows way, else None.

    Its own folder as Windows opens it (``\\\\wsl.localhost\\Ubuntu\\home\\me``) loses the prefix;
    another distribution's is no path of this one. A drive (``C:\\work``) is below its mount, which the
    distribution is asked for once.
    """
    share = environment.wsl_share(path)
    if share is not None:
        return share[1] if _same(share[0], distro) else None
    plain = environment.fast_windows_drive_to_wsl(path)
    if plain is None:
        return None
    mount = _mount(distro, str(path)[0])
    rest = plain[len("/mnt/c"):]
    return (mount.rstrip("/") + rest or "/") if mount is not None else plain


def _env() -> dict[str, str]:
    return {**os.environ, "WSL_UTF8": "1"}


def _plain(text: str) -> str:
    """A message of ``wsl.exe``: a version without ``WSL_UTF8`` writes UTF-16."""
    return text.replace("\0", "").strip()


class WslBackend(Backend):
    backend_id = "wsl"

    def __init__(self, distro: str, workdir: str = "") -> None:
        if not distro:
            raise RuntimeError(
                "wsl backend: no distribution. Add one in Settings > Devices or with "
                "`openprogram machines add <id> wsl distro=<name>`."
            )
        self.distro = distro
        self.workdir = workdir

    def _in_folder(self, command: str, cwd: str | None) -> str:
        """``command`` after a ``cd``: without one it starts in the Windows folder of the client."""
        start = cwd or self.workdir or "~"
        if start == "~":
            folder = "~"
        elif start.startswith("~/"):
            folder = "~/" + shlex.quote(start[2:])
        else:
            folder = shlex.quote(start)
        return f"cd {folder} || exit\n{command}"

    def _agent_command(self, command: str, cwd: str | None) -> str:
        """The command line; while agent work is bound, deletions in it go to
        the distribution's own trash (``host.sandbox.remote_delete``)."""
        from openprogram.host.sandbox import remote_delete
        return remote_delete.wrap(self._in_folder(command, cwd), remote_delete.SSH_TRASH_BASE,
                                  origin={"machine": self.machine_id or self.distro})

    def _argv(self, *program: str) -> list[str]:
        return [*client(), "--distribution", self.distro, "--exec", *program]

    def _login_argv(self, command: str, cwd: str | None) -> list[str]:
        return self._argv("sh", "-c", _LOGIN, "sh", self._agent_command(command, cwd))

    def run(self, command: str, timeout: float,
            cwd: str | None = None) -> RunResult:
        with running_on(self.machine_id):
            return self._run(command, timeout, cwd)

    def _run(self, command: str, timeout: float, cwd: str | None) -> RunResult:
        reason = unavailable(self.distro)
        if reason:
            return RunResult(exit_code=UNREACHABLE, stdout="", stderr=reason)
        try:
            proc = run_client(
                *long_command(self._login_argv(command, cwd)),
                timeout=timeout,
                env=_env(),
                creationflags=no_window_creation_flags(),
            )
        except subprocess.TimeoutExpired as e:
            return RunResult(
                exit_code=-1,
                stdout=decode_maybe(e.stdout),
                stderr=decode_maybe(e.stderr),
                timed_out=True,
            )
        except FileNotFoundError:
            return RunResult(exit_code=127, stdout="", stderr="wsl.exe is not on PATH")
        if proc.returncode in _CLIENT_FAILED:
            return RunResult(UNREACHABLE, "", _plain(proc.stderr) or _plain(proc.stdout) or "wsl.exe failed")
        return RunResult(proc.returncode, proc.stdout, proc.stderr)

    def run_bytes(self, command: str, *, data: bytes | None = None,
                  timeout: float = 60.0) -> tuple[int, bytes, bytes]:
        """Run ``command`` in the distribution with raw bytes in and out.

        Starts in the user's home. Returns ``(exit_code, stdout, stderr)``;
        exit code 255 means that
        ``wsl.exe`` could not start the distribution.
        """
        with running_on(self.machine_id):
            return self._run_bytes(command, data, timeout)

    def _run_bytes(self, command: str, data: bytes | None, timeout: float) -> tuple[int, bytes, bytes]:
        reason = unavailable(self.distro)
        if reason:
            return UNREACHABLE, b"", reason.encode("utf-8")
        argv, script = long_command(self._argv("sh", "-c", f"cd 2>/dev/null\n{command}"))
        try:
            proc = subprocess.run(
                argv,
                input=(script or b"") + (data or b""),
                capture_output=True,
                timeout=timeout,
                env=_env(),
                creationflags=no_window_creation_flags(),
            )
        except subprocess.TimeoutExpired:
            return -1, b"", f"wsl.exe timed out after {timeout:.0f}s".encode()
        except FileNotFoundError:
            return 127, b"", b"wsl.exe is not on PATH"
        if proc.returncode in _CLIENT_FAILED:
            said = _plain(decode_maybe(proc.stderr)) or _plain(decode_maybe(proc.stdout)) or "wsl.exe failed"
            return UNREACHABLE, b"", said.encode("utf-8")
        return proc.returncode, proc.stdout, proc.stderr

    def feed(self, command: str) -> subprocess.Popen:
        reason = unavailable(self.distro)
        if reason:
            raise RuntimeError(reason)
        argv, script = long_command(self._argv("sh", "-c", f"cd 2>/dev/null\n{command}"))
        try:
            return start_feed(self.machine_id, argv, script, env=_env(), creationflags=no_window_creation_flags())
        except FileNotFoundError as exc:
            raise RuntimeError("wsl.exe is not on PATH") from exc

    def program_client(self, command: str) -> tuple[list[str], dict[str, str] | None]:
        reason = unavailable(self.distro)
        if reason:
            raise RuntimeError(reason)
        return self._argv("sh", "-c", command), _env()

    def marked(self, command: str) -> tuple[str, dict | None]:
        from openprogram.host.backend.program import marked_command
        run, end = marked_command(command)
        argv, script = long_command(self._argv("sh", "-c", end))
        return run, {"args": argv, "env": _env(), "creationflags": no_window_creation_flags(),
                     **({"_stdin": script.decode("utf-8")} if script is not None else {})}

    def spawn_spec(self, command: str, cwd: str | None = None) -> dict:
        reason = unavailable(self.distro)
        if reason:
            raise RuntimeError(reason)
        argv, script = long_command(self._login_argv(command, cwd))
        spec = {"args": argv, "env": _env(), "creationflags": no_window_creation_flags()}
        if script is not None:
            spec["_stdin"] = script.decode("utf-8")
        return spec

    def spawn(self, command: str,
              cwd: str | None = None) -> subprocess.Popen:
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
