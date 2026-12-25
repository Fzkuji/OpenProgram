"""The person's Claude Code, run in its stream-JSON mode: one process per conversation.

``claude -p --input-format stream-json --output-format stream-json`` reads
JSON lines on stdin (the person's message, and control requests such as
``initialize`` and ``interrupt``) and writes JSON lines on stdout: the
session's ``system`` / ``stream_event`` / ``assistant`` / ``user`` /
``result`` messages, and its own control requests (``can_use_tool`` when
``--permission-prompt-tool stdio`` sends permission prompts here). This is
the protocol Anthropic's Agent SDK speaks to the same program. A conversation's
turn runs in one process (``Pool``), closed when the turn ends so the Claude app
can go on with the session; model, effort and permission mode change in the
running process by control requests.

Which Claude Code: ``OPENPROGRAM_CLAUDE_BINARY``, else the newest version of
every one installed: the builds the Claude desktop app installed for
itself, ``~/.claude/local/claude``, ``~/.local/bin/claude`` and every
``claude`` on PATH and on the login shell's PATH (:func:`pick`). All of them
share the one sign-in ``claude auth login`` saves. When Claude Code says it has none
(``account.py``), the Anthropic API key set in OpenProgram's Model Services is handed
to it (``ANTHROPIC_API_KEY``), so its turns are billed to that API account.
"""
from __future__ import annotations

import itertools
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.runtime.harnesses import kept, launch
from openprogram.runtime.harnesses.failure import stopped

_log = logging.getLogger(__name__)

#: Environment a nested Claude Code must not inherit from one running OpenProgram.
_NESTED_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")


class ClaudeError(Exception):
    def __init__(self, message: str, *, exited: bool = False, zh: str = "") -> None:
        super().__init__(message)
        self.zh = zh
        self.exited = exited


def app_dir() -> Path:
    """The Claude desktop app's data folder (``external_import.app_sync.claude_app_dir``)."""
    from openprogram.state.store.session.external_import.app_sync import claude_app_dir
    return claude_app_dir()


def _absolute_env(name: str) -> str:
    value = os.environ.get(name) or ""
    return value if value and os.path.isabs(value) else ""


def _version_key(text: str) -> tuple:
    return tuple(int(part) for part in re.findall(r"\d+", text)[:4])


def app_binaries() -> list[Path]:
    """The Claude Code builds the Claude app installed, newest first: on a Mac
    ``claude-code/<version>/<build>/claude.app/Contents/MacOS/claude``, on Windows
    ``claude-code/<version>/claude.exe`` (magpie ``desktopdir``)."""
    from openprogram.state.store.session.external_import.app_sync import claude_app_dirs
    found: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for base in claude_app_dirs():
        root = base / "claude-code"
        candidates = [(path.parents[4].name, path) for path in root.glob("*/*/claude.app/Contents/MacOS/claude")
                      if path.is_file()]
        candidates += [(path.parent.name, path) for path in root.glob("*/claude.exe") if path.is_file()]
        for version, path in candidates:
            try:
                key = os.path.normcase(os.path.realpath(path))
            except OSError:
                key = str(path)
            if key in seen:
                continue
            seen.add(key)
            found.append((version, path))
    found.sort(key=lambda item: _version_key(item[0]), reverse=True)
    return [path for _version, path in found]


def binary_path(ask: Optional[Callable[[str], str]] = None) -> Optional[str]:
    """The Claude Code to run: ``OPENPROGRAM_CLAUDE_BINARY`` when set, else the newest of
    every install found (:func:`installs`, :func:`pick`, which ``ask`` goes to); None when
    there is none."""
    configured = os.environ.get("OPENPROGRAM_CLAUDE_BINARY")
    if configured and Path(configured).is_file():
        return configured
    return pick(installs(), ask=ask or version_of)


def binary_version(binary: str) -> str:
    from openprogram.host._platform.process_ownership import run_with_deadline
    try:
        out = run_with_deadline([*command(binary), "--version"], text=True, errors="replace", timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    match = re.search(r"\d+\.\d+\.\d+", out or "")
    return match.group(0) if match else ""


#: How long the login shell's PATH is kept before it is asked again.
LOGIN_PATH_SECONDS = 3600.0
_login: tuple[float, list[str]] = (0.0, [])
#: When it was last found to be another one than before.
_login_changed = 0.0
_login_lock = threading.Lock()
_asking_login = threading.Lock()
#: The files a login shell takes its PATH from (nvm's too: the version its shell line picks).
_LOGIN_FILES = (".zshenv", ".zprofile", ".zshrc", ".zlogin", ".bash_profile", ".bash_login", ".profile", ".bashrc",
                ".config/fish/config.fish", ".nvm/alias/default")
_LOGIN_FILES_OF_ALL = ("/etc/profile", "/etc/zshenv", "/etc/zprofile", "/etc/zshrc", "/etc/bashrc", "/etc/paths",
                       "/etc/paths.d")


def _login_dirs() -> list[str]:
    """The folders on the login shell's PATH: the Worker started from the desktop app
    has a short one. On Windows, which has no login shell, the PATH the registry has now,
    the machine's then the user's: what a terminal opened now gets, while a Worker started
    before Claude Code's installer added ~/.local/bin has the old one (magpie
    ``proc.LoginPath``), read each time. Elsewhere one shell is asked for all who wait, at
    most once an hour, and only the first time does anyone wait. What it said last is answered
    at once and asked again behind the answer once it is old, as what it said to the Worker
    before this one is, while the files known to set it are the same."""
    global _login
    import sys
    if sys.platform == "win32":
        return _registry_path()
    with _login_lock:
        # Once :func:`forget_login_path` was called, only the shell itself answers.
        if not any(_login) and kept.in_worker():
            last = kept.get("login-path", _login_stamp())
            if last is not None:
                _login = (float("-inf"), last)
        at, dirs = _login
    if at:
        if time.monotonic() - at >= LOGIN_PATH_SECONDS and _asking_login.acquire(blocking=False):
            _ask_login_behind()
        return dirs
    with _asking_login:
        with _login_lock:
            at, dirs = _login
        return dirs if at else _ask_login()


def login_path_unchanged_since(at: float) -> bool:
    """Whether a program looked for at ``at`` was looked for on the login shell's PATH as it is known now."""
    with _login_lock:
        return at > _login_changed


def _login_stamp() -> list:
    home = Path.home()
    folder = Path(os.environ.get("ZDOTDIR") or home)
    files = [folder / name if name.startswith(".z") else home / name for name in _LOGIN_FILES]
    return [os.environ.get("SHELL"), os.environ.get("PATH"), *kept.stamps_of([*files, *map(Path, _LOGIN_FILES_OF_ALL)])]


def _ask_login() -> list[str]:
    """Ask the login shell now; the caller holds ``_asking_login``. When it says another PATH
    than before, the harnesses are read again: what they found was on the PATH before."""
    global _login, _login_changed
    stamp = _login_stamp()
    said = _shell_path()
    with _login_lock:
        at, last = _login
        dirs = said or last  # it may not answer this time
        # By where the folders are: a version manager can give each shell a link of its own.
        changed = bool(at or last) and [*map(os.path.realpath, dirs)] != [*map(os.path.realpath, last)]
        _login = (time.monotonic(), dirs)
        if changed:
            _login_changed = _login[0]
    if said and kept.in_worker():
        kept.put("login-path", stamp, said)
    if changed:
        from openprogram.runtime.harnesses.models import read_all_again
        read_all_again()
    return dirs


def _ask_login_behind() -> None:
    """Ask it again on a thread, which releases ``_asking_login``; the caller holds it."""
    def ask() -> None:
        try:
            _ask_login()
        finally:
            _asking_login.release()

    try:
        threading.Thread(target=ask, daemon=True, name="login-path").start()
    except RuntimeError:  # this process is ending
        _asking_login.release()


def forget_login_path() -> None:
    """Ask the login shell again at the next search: a program was installed. What it said last
    stays to be compared with, so that another PATH is noticed."""
    global _login
    with _login_lock:
        _login = (0.0, _login[1])


def which_in_login_shell(name: str) -> Optional[str]:
    """Locate ``name`` on the cached login shell PATH (macOS/Linux) without spawning
    a fresh login shell per harness; on Windows, on the PATH the registry has now and in
    the folders tools are installed in, for one installed since the Worker started."""
    import sys
    if sys.platform == "win32":
        from openprogram.host._platform.tool_folders import which_windows
        return which_windows(name, [*_login_dirs(), *_tool_dirs()])
    elif not os.environ.get("SHELL"):
        return None
    else:
        dirs = _login_dirs()
    if not dirs:
        return None
    return shutil.which(name, path=os.pathsep.join(dirs))


def node_path_env() -> dict[str, str]:
    """A ``PATH`` with Node's folder for an npm-installed agent, which runs ``node``: only on
    Windows, and only where this process' own PATH, older than Node's install, has none."""
    import sys
    if sys.platform != "win32" or shutil.which("node"):
        return {}
    node = which_in_login_shell("node")
    return {"PATH": os.pathsep.join([os.environ.get("PATH", ""), os.path.dirname(node)])} if node else {}


def _shell_path() -> list[str]:
    shell = os.environ.get("SHELL")
    if not shell:
        return []
    try:
        out = subprocess.run([shell, "-lic", 'printf "\\n%s" "$PATH"'], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=10, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    lines = (out or "").strip().splitlines()
    return [d for d in (lines[-1].strip().split(os.pathsep) if lines else []) if d]


def _registry_path() -> list[str]:
    from openprogram.host._platform.tool_folders import registry_path
    return registry_path()


def _tool_dirs() -> list[str]:
    """Where a user's command-line tools are installed though PATH may not say so (magpie
    ``proc.UserBinDirs``): on Windows ``tool_folders.windows_user_tools``; ~/.local/bin elsewhere."""
    import sys
    if sys.platform != "win32":
        return [str(Path.home() / ".local" / "bin")]
    from openprogram.host._platform.tool_folders import windows_user_tools
    return windows_user_tools()


#: npm's sh shim line that runs a program of its package directly (cmd-shim).
_NPM_SHIM_EXE = re.compile(r'^\s*exec "\$basedir/([^"$]+\.exe)"\s+"\$@"', re.M)


def _npm_shim_exe(path: str) -> str:
    """The Windows program npm's sh shim at ``path`` runs, where it is (Claude Code's is
    ``node_modules\\@anthropic-ai\\claude-code\\bin\\claude.exe``); "" when ``path`` is no such
    shim or its program is gone. A file with no extension is never run on Windows itself
    (magpie ``npmShimExe``)."""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > 64 * 1024:
            return ""
        with open(path, encoding="utf-8", errors="replace") as handle:
            match = _NPM_SHIM_EXE.search(handle.read())
    except OSError:
        return ""
    if not match:
        return ""
    relative = os.path.normpath(match.group(1))
    if os.path.isabs(relative) or relative.startswith(".."):
        return ""
    exe = os.path.join(os.path.dirname(path), relative)
    return exe if os.path.isfile(exe) else ""


def _in_folder(folder: str, windows: bool) -> list[str]:
    """The Claude Code programs ``folder`` may hold: ``claude``; on Windows ``claude.exe``,
    npm's ``claude.cmd`` and the program npm's sh shim runs (magpie ``toolIn``)."""
    if not windows:
        return [os.path.join(folder, "claude")]
    found = [os.path.join(folder, "claude.exe"), os.path.join(folder, "claude.cmd")]
    shim = _npm_shim_exe(os.path.join(folder, "claude"))
    return [*found, shim] if shim else found


def installs() -> list[str]:
    """Every Claude Code found, each once by where its links lead, in the order one is
    taken when none's version is known: the Claude app's builds (newest first), the
    native installer's, then ``claude`` on PATH, on the login shell's PATH (the registry's
    on Windows) and in the folders tools are installed in."""
    import sys
    windows = sys.platform == "win32"
    home = Path.home()
    found = [*map(str, app_binaries()), str(home / ".claude" / "local" / ("claude.exe" if windows else "claude"))]
    folders = [str(home / ".local" / "bin"), *os.environ.get("PATH", "").split(os.pathsep),
               *_login_dirs(), *_tool_dirs()]
    if windows:
        from openprogram.host._platform.tool_folders import folders_with
        folders = folders_with("claude", folders)
    for folder in folders:
        if folder:
            found += _in_folder(folder, windows)
    out: list[str] = []
    seen: set[str] = set()
    for path in found:
        if not os.path.isfile(path):
            continue    # resolving a path asks for each folder in it
        try:
            real = os.path.realpath(path)
        except OSError:
            continue
        key = os.path.normcase(real)
        if key in seen or not os.access(real, os.X_OK):
            continue
        seen.add(key)
        out.append(path)
    return out


def command(binary: str) -> list[str]:
    """The start of the argv that runs ``binary``, which its arguments follow: for npm's
    ``claude.cmd`` the program that batch file runs."""
    return launch.command(binary)


_SEMVER = re.compile(r"(?<![\d.])(\d+\.\d+\.\d+)(?![\d.])")


def installed_version(path: str) -> str:
    """The version of the Claude Code at ``path`` as where it is installed says, running
    nothing (magpie ``claudecode/own.go`` ``installedVersion``): the Claude app's
    ``claude-code/<version>/`` folder, the native installer's ``versions/<version>``, an
    npm install's ``package.json``, Homebrew's ``Caskroom/claude-code/<version>/``; "" when
    it says none."""
    import json
    try:
        real = Path(os.path.realpath(path))
    except OSError:
        return ""
    parts = real.parts
    for index, part in enumerate(parts[:-1]):
        if part == "claude-code" and _SEMVER.fullmatch(parts[index + 1]):
            return parts[index + 1]  # the Claude app's build, or Homebrew's Caskroom
    if real.parent.name == "versions" and _SEMVER.fullmatch(real.name):
        return real.name
    for folder in list(real.parents)[:4]:
        package = folder / "package.json"
        if not package.is_file():
            continue
        try:
            data = json.loads(package.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        if isinstance(data, dict) and data.get("name") == "@anthropic-ai/claude-code":
            version = str(data.get("version") or "")
            return version if _SEMVER.fullmatch(version) else ""
        return ""
    return ""


def version_of(path: str) -> str:
    """What ``claude --version`` said last, for the same file (magpie ``VersionOf``)."""
    return launch.version_of(path, binary_version)


def ask_version(path: str) -> str:
    """What ``claude --version`` says now, for a reading of the harness."""
    return launch.ask_version(path, binary_version)


def pick(candidates: list[str], read: Callable[[str], str] = installed_version,
         ask: Callable[[str], str] = version_of) -> Optional[str]:
    """The newest of ``candidates`` (magpie ``claudecode/own.go`` ``Own``): a machine can
    have an old Claude Code first on PATH and a newer one after it, or two npm installs in
    two Node versions. Each one's version is read where it is installed (``read``); one
    that says none is asked (``ask``, its ``--version``), all of those at once and only when there is
    more than one to choose from. A version that cannot be read is unknown, and an unknown one is never
    taken over one whose version is known: an install that cannot say its version is
    likely one that does not start. With none known, the first is taken."""
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    versions = [read(path) for path in candidates]
    silent = [index for index, version in enumerate(versions) if not version]
    if silent:
        with ThreadPoolExecutor(max_workers=len(silent), thread_name_prefix="claude-version") as pool:
            for index, version in zip(silent, pool.map(ask, [candidates[index] for index in silent]), strict=True):
                versions[index] = version
    best: Optional[tuple[tuple, int, str]] = None
    for index, (path, version) in enumerate(zip(candidates, versions, strict=True)):
        if not version:
            continue
        rank = (_version_key(version), -index, path)
        if best is None or rank > best:
            best = rank
    return best[2] if best is not None else candidates[0]


def settings_key() -> Optional[str]:
    """The Anthropic API key set in OpenProgram's Model Services, or None.

    Only an API key: Anthropic's sign-in tokens are never handed on."""
    try:
        from openprogram.models.auth.resolver import resolve_store_api_key_sync
        return resolve_store_api_key_sync("anthropic") or None
    except Exception as exc:  # no traceback: it could carry key material
        _log.debug("no Anthropic key for Claude Code (%s)", type(exc).__name__)
        return None


def child_env(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _NESTED_ENV}
    env.update(extra or {})
    return env


class ClaudeProcess:
    """One ``claude -p`` in stream-JSON mode."""

    def __init__(self, argv: list[str], *, cwd: Optional[str] = None, env: Optional[dict[str, str]] = None,
                 program: Any = None) -> None:
        self.argv = argv
        self.cwd = cwd
        self.env = env
        #: ``host.backend.program.Program`` when it runs on another machine; folder and environment are set there.
        self.program = program
        self.messages: "queue.Queue[dict]" = queue.Queue()
        self._process: Optional[subprocess.Popen] = None
        self._stderr: deque[str] = deque(maxlen=40)
        self._ids = itertools.count(1)
        self._answers: dict[str, "queue.Queue[dict]"] = {}
        self._answers_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self.exited = threading.Event()
        self.withdrawn: set[str] = set()  # requests Claude Code took back (``control_cancel_request``)

    @property
    def pid(self) -> Optional[int]:
        return self._process.pid if self._process is not None else None

    def start(self) -> None:
        from openprogram.host._platform.process_ownership import process_tree_popen_kwargs
        options = {"text": True, "encoding": "utf-8", "errors": "replace", "bufsize": 1, **process_tree_popen_kwargs()}
        if self.program is not None:
            try:
                self._process = self.program.popen(**options)
            except RuntimeError as exc:
                raise ClaudeError(str(exc)) from exc
        else:
            env = child_env(self.env)
            try:
                argv = launch.start_argv(self.argv, env)
            except launch.CommandLineError as exc:
                raise ClaudeError(str(exc)) from exc
            self._process = subprocess.Popen(
                argv, cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, **options,
            )
        self._stderr_reader = threading.Thread(target=self._read_stderr, name="claude-stderr", daemon=True)
        self._stderr_reader.start()
        threading.Thread(target=self._read, name="claude-reader", daemon=True).start()

    @property
    def alive(self) -> bool:
        return self._process is not None and self._process.poll() is None and not self.exited.is_set()

    def stderr_tail(self) -> str:
        return "\n".join(self._stderr)

    def send(self, message: dict) -> None:
        assert self._process is not None and self._process.stdin is not None
        try:
            with self._write_lock:
                self._process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                self._process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise ClaudeError(**stopped("Claude Code"), exited=True) from exc

    def control(self, request: dict, *, timeout: float = 60) -> dict:
        """Send a control request and wait for its answer."""
        request_id = f"op_{next(self._ids)}"
        answer: "queue.Queue[dict]" = queue.Queue()
        with self._answers_lock:
            self._answers[request_id] = answer
        if self.exited.is_set():
            with self._answers_lock:
                self._answers.pop(request_id, None)
            raise ClaudeError(**stopped("Claude Code"), exited=True)
        try:
            self.send({"type": "control_request", "request_id": request_id, "request": request})
            try:
                response = answer.get(timeout=timeout)
            except queue.Empty:
                raise ClaudeError(f"Claude Code did not answer {request.get('subtype')}") from None
        finally:
            with self._answers_lock:
                self._answers.pop(request_id, None)
        if response.get("subtype") == "error":
            raise ClaudeError(str(response.get("error") or "Claude Code refused the request"),
                              exited=bool(response.get("exited")))
        return response.get("response") or {}

    def control_async(self, request: dict) -> None:
        """Send a control request without waiting (an interrupt)."""
        self.send({"type": "control_request", "request_id": f"op_{next(self._ids)}", "request": request})

    def respond(self, request_id: str, response: dict) -> None:
        self.send({"type": "control_response",
                   "response": {"subtype": "success", "request_id": request_id, "response": response}})

    def end_input(self) -> None:
        try:
            if self._process is not None and self._process.stdin is not None:
                self._process.stdin.close()
        except OSError:
            pass

    @staticmethod
    def _close_pipes(process: Any) -> None:
        for stream in (
            getattr(process, "stdin", None),
            getattr(process, "stdout", None),
            getattr(process, "stderr", None),
        ):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError, RuntimeError):
                    pass

    def close(self, wait: float = 3.0) -> None:
        self.end_input()
        if self._process is None:
            return
        try:
            self._process.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            self.kill()
        self._close_pipes(self._process)

    def kill(self) -> None:
        process = self._process
        if process is None:
            return
        if process.poll() is None:
            from openprogram.host._platform.processes import kill_process_tree
            kill_process_tree(process.pid)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
        self._close_pipes(process)
        if self.program is not None:
            try:
                self.program.end()
            except Exception:  # noqa: BLE001 - the next start for the conversation ends it
                _log.info("Claude Code not ended on its machine", exc_info=True)

    def drop_pending(self) -> None:
        """Forget messages no turn is waiting for (a turn starts on an empty queue)."""
        self.withdrawn.clear()  # requests withdrawn in an earlier turn are long settled
        while True:
            try:
                message = self.messages.get_nowait()
            except queue.Empty:
                return
            if message.get("type") == "openprogram/exited":
                self.messages.put(message)
                return

    def _read(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        try:
            for line in self._process.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(message, dict):
                    continue
                if message.get("type") == "control_response":
                    response = message.get("response") or {}
                    with self._answers_lock:
                        waiting = self._answers.get(str(response.get("request_id")))
                    if waiting is not None:
                        waiting.put(response)
                    continue
                if message.get("type") == "control_cancel_request" and message.get("request_id"):
                    self.withdrawn.add(str(message["request_id"]))
                self.messages.put(message)
        except (OSError, ValueError):
            _log.debug("Claude Code output not read", exc_info=True)
        finally:
            # Whoever waits on this process hears that it is gone, with all it said on stderr.
            reader = getattr(self, "_stderr_reader", None)
            if reader is not None and reader is not threading.current_thread():
                reader.join(timeout=1)
            self.exited.set()
            with self._answers_lock:
                waiters = list(self._answers.values())
                self._answers.clear()
            for waiting in waiters:
                waiting.put({"subtype": "error", "error": "Claude Code stopped", "exited": True})
            self.messages.put({"type": "openprogram/exited"})

    def _read_stderr(self) -> None:
        process = self._process
        stderr = process.stderr if process is not None else None
        if stderr is None:
            return
        try:
            for line in stderr:
                if line.strip():
                    self._stderr.append(line.rstrip())
        except (OSError, ValueError, RuntimeError):
            pass


def stream_args(binary: str) -> list[str]:
    """Stream-JSON both ways, partial messages, permission prompts sent here, and summarised
    adaptive thinking (as T3 Code and Paseo start it through the Agent SDK)."""
    return [*command(binary), "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--include-partial-messages", "--permission-prompt-tool", "stdio",
            "--thinking", "adaptive", "--thinking-display", "summarized"]


def read_listing(binary: str, config_dir: Optional[str] = None, machine: Any = None) -> dict:
    """What Claude Code offers and how it is signed in, from its ``initialize`` answer; no turn
    runs. ``config_dir``: the config folder it is asked on, when not the one a plain ``claude`` uses.
    ``machine``: where ``binary`` is, when that is another machine."""
    import tempfile
    env = {"CLAUDE_CONFIG_DIR": config_dir} if config_dir else None
    if machine is not None:
        from openprogram.runtime.harnesses.machine import program
        process = ClaudeProcess(stream_args(binary), program=program(machine, stream_args(binary), cwd="/tmp"))
    else:
        process = ClaudeProcess(stream_args(binary), cwd=tempfile.gettempdir(), env=env)
    process.start()
    try:
        return process.control({"subtype": "initialize"}, timeout=60)
    finally:
        process.kill()


# -- one process per conversation -------------------------------------------

#: How long a conversation keeps its Claude Code process after a turn: none. A
#: running one holds the session in ``~/.claude/sessions``, and the Claude app and
#: ``claude --resume`` refuse a session another process holds.
IDLE_SECONDS = 0.0
#: How long a process closed at its turn's end may take to finish writing before it is ended.
TURN_END_GRACE_SECONDS = 15.0


class Live:
    """A conversation's running Claude Code and what it was last told."""

    # ``busy`` is 1 while a turn runs on it; the pool's lock guards it.

    def __init__(self, process: ClaudeProcess, identity: tuple) -> None:
        self.process = process
        self.identity = identity
        self.busy = 0
        self.used = time.monotonic()
        self.loaded_at = time.time()
        self.model: Optional[str] = None
        self.effort: Optional[str] = None
        self.mode: Optional[str] = None
        self.allow_bypass: bool = False
        # A turn ran in a process of its own meanwhile: this one's session is behind.
        self.behind = False
        # The environment it was started with beyond OpenProgram's (the Model Services key).
        self.env: Optional[dict[str, str]] = None
        # On OpenProgram's model: the user's settings.json model before it started.
        self.user_model: Optional[tuple] = None


class Pool:
    """Each conversation's Claude Code process, closed when idle (``idle_seconds``; 0
    closes it as soon as its turn ends).

    A process is known by the session it holds, its folder and its agent;
    the model, effort and permission mode change in the running process."""

    def __init__(self, idle_seconds: float = IDLE_SECONDS) -> None:
        self.idle_seconds = idle_seconds
        self._entries: dict[str, Live] = {}
        self._loose: set[Live] = set()  # started for one turn while another held the branch
        # A conversation's process closing after its turn. The next start waits for it: a
        # session another process still holds is resumed as a copy under a new id.
        self._closing: dict[str, set[threading.Thread]] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._reaper: Optional[threading.Thread] = None

    def _close_later(self, key: str, close: Callable[[], None]) -> None:
        """Run ``close`` off the turn's path, recorded under ``key`` until it is done so the
        conversation's next start waits for it. Called under the lock."""
        def run() -> None:
            try:
                close()
            finally:
                with self._lock:
                    closers = self._closing.get(key)
                    if closers is not None:
                        closers.discard(thread)
                        if not closers:
                            self._closing.pop(key, None)

        thread = threading.Thread(target=run, name="claude-process-close", daemon=True)
        self._closing.setdefault(key, set()).add(thread)
        thread.start()

    def pids(self) -> set[int]:
        """The process ids of every Claude Code this Worker runs."""
        with self._lock:
            lives = [*self._entries.values(), *self._loose]
        return {pid for pid in (live.process.pid for live in lives) if pid}

    def wait_closed(self, key: str, cancel: Optional[threading.Event] = None) -> None:
        """Wait for the conversation's previous processes to finish closing: a session
        another process still holds cannot be taken over. Ends early on ``cancel``."""
        deadline = time.monotonic() + TURN_END_GRACE_SECONDS + 10
        while True:
            with self._lock:
                closers = list(self._closing.get(key, ()))
            if not closers or time.monotonic() >= deadline or (cancel is not None and cancel.is_set()):
                return
            closers[0].join(0.25)

    def get(self, key: str, identity: tuple) -> Optional[Live]:
        """The conversation's idle process when it holds ``identity``; an idle one holding
        another is stopped. A process running a turn is never shared or stopped. Waits
        first for the conversation's last processes to finish closing."""
        self.wait_closed(key)
        with self._lock:
            live = self._entries.get(key)
            if live is None or live.busy:
                return None
            if live.identity == identity and live.process.alive and not live.behind:
                live.busy = 1
                live.used = time.monotonic()
                return live
            self._entries.pop(key, None)
        live.process.close()
        return None

    def put(self, key: str, live: Live) -> None:
        """Keep ``live`` as the conversation's process, unless another is running a turn:
        then ``live`` serves this turn alone and is closed when it is released."""
        live.busy = 1
        with self._lock:
            current = self._entries.get(key)
            if current is not None and current.busy:
                self._loose.add(live)
                return
            self._entries[key] = live
            if self.idle_seconds > 0 and (self._reaper is None or not self._reaper.is_alive()):
                self._reaper = threading.Thread(target=self._reap_loop, name="claude-pool-reaper", daemon=True)
                self._reaper.start()
        if current is not None:
            current.process.close()

    def release(self, key: str, live: Live, *, broken: bool = False) -> None:
        live.busy = 0
        live.used = time.monotonic()
        with self._lock:
            if live in self._loose:
                current = self._entries.get(key)
                if current is not None:
                    current.behind = True
            self._loose.discard(live)
            kept = self._entries.get(key) is live
            if kept and (broken or not live.process.alive or self.idle_seconds <= 0):
                self._entries.pop(key, None)
                kept = False
            if not kept and not broken:
                # Off the turn's path, with time to finish writing the session's transcript.
                self._close_later(key, lambda: live.process.close(wait=TURN_END_GRACE_SECONDS))
        if broken:
            live.process.kill()

    def close_all(self) -> None:
        self._stop_event.set()
        with self._lock:
            entries = list(self._entries.values()) + list(self._loose)
            self._entries.clear()
            self._loose.clear()
        for live in entries:
            live.process.close()

    def _reap_loop(self) -> None:
        while not self._stop_event.wait(30.0):
            now = time.monotonic()
            with self._lock:
                idle = [key for key, live in self._entries.items()
                        if live.busy == 0 and now - live.used >= self.idle_seconds]
                for key in idle:
                    self._close_later(key, self._entries.pop(key).process.close)


_pool: Optional[Pool] = None
_pool_lock = threading.Lock()


def pool() -> Pool:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = Pool()
                import atexit
                atexit.register(_pool.close_all)
    return _pool
