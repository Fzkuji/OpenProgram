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
share the one sign-in ``claude auth login`` saves. When Claude Code has none, the Anthropic
API key set in OpenProgram's Model Services is handed to it
(``ANTHROPIC_API_KEY``), so its turns are billed to that API account.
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
from pathlib import Path
from typing import Callable, Optional

_log = logging.getLogger(__name__)

#: Environment a nested Claude Code must not inherit from one running OpenProgram.
_NESTED_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")


class ClaudeError(Exception):
    def __init__(self, message: str, *, exited: bool = False) -> None:
        super().__init__(message)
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


def binary_path() -> Optional[str]:
    """The Claude Code to run: ``OPENPROGRAM_CLAUDE_BINARY`` when set, else the newest of
    every install found (:func:`installs`, :func:`pick`); None when there is none."""
    configured = os.environ.get("OPENPROGRAM_CLAUDE_BINARY")
    if configured and Path(configured).is_file():
        return configured
    return pick(installs())


def binary_version(binary: str) -> str:
    try:
        out = subprocess.run([*command(binary), "--version"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    match = re.search(r"\d+\.\d+\.\d+", out or "")
    return match.group(0) if match else ""


#: How long the login shell's PATH is kept before it is asked again.
LOGIN_PATH_SECONDS = 3600.0
_login: tuple[float, list[str]] = (0.0, [])
_login_lock = threading.Lock()


def _login_dirs() -> list[str]:
    """The folders on the login shell's PATH: the Worker started from the desktop app
    has a short one. On Windows, which has no login shell, the PATH the registry has now,
    the machine's then the user's: what a terminal opened now gets, while a Worker started
    before Claude Code's installer added ~/.local/bin has the old one (magpie
    ``proc.LoginPath``). Asked at most once an hour."""
    global _login
    import sys
    with _login_lock:
        at, dirs = _login
        if at and time.monotonic() - at < LOGIN_PATH_SECONDS:
            return dirs
    resolved = _registry_path() if sys.platform == "win32" else _shell_path()
    with _login_lock:
        at, dirs = _login
        if at and time.monotonic() - at < LOGIN_PATH_SECONDS:
            return dirs
        _login = (time.monotonic(), resolved)
        return resolved


def which_in_login_shell(name: str) -> Optional[str]:
    """Locate ``name`` on the cached login shell PATH (macOS/Linux) without spawning
    a fresh login shell per harness."""
    import sys
    if sys.platform == "win32" or not os.environ.get("SHELL"):
        return None
    dirs = _login_dirs()
    if not dirs:
        return None
    return shutil.which(name, path=os.pathsep.join(dirs))


def _shell_path() -> list[str]:
    shell = os.environ.get("SHELL")
    if not shell:
        return []
    try:
        out = subprocess.run([shell, "-lic", 'printf "\\n%s" "$PATH"'], capture_output=True, text=True,
                             timeout=10, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    lines = (out or "").strip().splitlines()
    return [d for d in (lines[-1].strip().split(os.pathsep) if lines else []) if d]


def _registry_path() -> list[str]:
    try:
        import winreg
    except ImportError:
        return []
    dirs: list[str] = []
    for root, key_path in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                           (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(root, key_path) as key:
                value, _kind = winreg.QueryValueEx(key, "Path")
        except OSError:
            continue
        value = os.path.expandvars(str(value or ""))
        dirs += [d.strip() for d in value.split(";") if d.strip()]
    return dirs


def _tool_dirs() -> list[str]:
    """Where a user's command-line tools are installed though PATH may not say so (magpie
    ``proc.UserBinDirs``): the native installer's ~/.local/bin, npm's, bun's, Volta's,
    pnpm's and mise's on Windows; ~/.local/bin elsewhere."""
    import sys
    home = Path.home()
    if sys.platform != "win32":
        return [str(home / ".local" / "bin")]
    roaming = _absolute_env("APPDATA") or str(home / "AppData" / "Roaming")
    local = _absolute_env("LOCALAPPDATA") or str(home / "AppData" / "Local")
    mise = _absolute_env("MISE_DATA_DIR") or os.path.join(_absolute_env("XDG_DATA_HOME") or local, "mise")
    bun = _absolute_env("BUN_INSTALL")
    dirs = [os.path.join(roaming, "npm"), str(home / ".local" / "bin"),
            os.path.join(bun, "bin") if bun else "", str(home / ".bun" / "bin"),
            os.path.join(local, "Volta", "bin"), os.path.join(local, "pnpm"), os.path.join(mise, "shims")]
    return [d for d in dirs if d]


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
    for folder in [str(home / ".local" / "bin"), *os.environ.get("PATH", "").split(os.pathsep),
                   *_login_dirs(), *_tool_dirs()]:
        if folder:
            found += _in_folder(folder, windows)
    out: list[str] = []
    seen: set[str] = set()
    for path in found:
        try:
            real = os.path.realpath(path)
        except OSError:
            continue
        key = os.path.normcase(real)
        if key in seen or not os.path.isfile(real) or not os.access(real, os.X_OK):
            continue
        seen.add(key)
        out.append(path)
    return out


def command(binary: str) -> list[str]:
    """How to start ``binary``: npm's ``claude.cmd`` goes through ``cmd.exe``, which
    Windows' CreateProcess needs for a batch file."""
    if binary.lower().endswith((".cmd", ".bat")):
        return [os.environ.get("COMSPEC") or "cmd.exe", "/c", binary]
    return [binary]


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


#: ``--version`` answers by path: (where its links lead, size, mtime), the version, when asked.
_versions: dict[str, tuple[tuple, str, float]] = {}
_versions_lock = threading.Lock()
#: A Claude Code that did not say its version is asked again after this long.
UNKNOWN_VERSION_SECONDS = 60.0


def version_of(path: str) -> str:
    """What ``claude --version`` says, kept while the file is the same one (magpie
    ``VersionOf``): asking again costs a stat. One that could not say is asked again
    after a minute."""
    try:
        real = os.path.realpath(path)
        st = os.stat(real)
    except OSError:
        return ""
    stamp = (real, st.st_size, st.st_mtime_ns)
    with _versions_lock:
        known = _versions.get(path)
    if known and known[0] == stamp and (known[1] or time.monotonic() - known[2] < UNKNOWN_VERSION_SECONDS):
        return known[1]
    version = binary_version(path)
    with _versions_lock:
        _versions[path] = (stamp, version, time.monotonic())
    return version


def pick(candidates: list[str], read: Callable[[str], str] = installed_version,
         ask: Callable[[str], str] = version_of) -> Optional[str]:
    """The newest of ``candidates`` (magpie ``claudecode/own.go`` ``Own``): a machine can
    have an old Claude Code first on PATH and a newer one after it, or two npm installs in
    two Node versions. Each one's version is read where it is installed (``read``); one
    that says none is asked (``ask``, its ``--version``), only when there is more than one
    to choose from. A version that cannot be read is unknown, and an unknown one is never
    taken over one whose version is known: an install that cannot say its version is
    likely one that does not start. With none known, the first is taken."""
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    best: Optional[tuple[tuple, int, str]] = None
    for index, path in enumerate(candidates):
        version = read(path) or ask(path)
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


def own_sign_in(account: dict) -> bool:
    """Whether Claude Code reports a sign-in of its own (its ``initialize`` answer's
    ``account``): a saved login, an API key it was given, or a cloud provider."""
    return (str(account.get("tokenSource") or "none") != "none"
            or str(account.get("apiKeySource") or "none") != "none"
            or str(account.get("apiProvider") or "firstParty") != "firstParty")


def saved_login(config_dir: Optional[str] = None) -> bool:
    """Whether ``claude auth login`` has a login saved now for the config folder
    ``config_dir`` (default: ``CLAUDE_CONFIG_DIR``, else ``~/.claude``): the keychain
    item's presence on macOS (its value is never read), else the credentials file's."""
    import hashlib
    import sys
    config_dir = config_dir or os.environ.get("CLAUDE_CONFIG_DIR")
    if sys.platform == "darwin":
        names = ["Claude Code-credentials"]
        if config_dir:  # Claude Code names a separate config folder's item by its hash
            names.insert(0, "Claude Code-credentials-" + hashlib.sha256(config_dir.encode()).hexdigest()[:8])
        for name in names:
            try:
                if subprocess.run(["security", "find-generic-password", "-s", name],
                                  capture_output=True, timeout=5).returncode == 0:
                    return True
            except (OSError, subprocess.SubprocessError):
                return False
        return False
    home = Path(config_dir or Path.home() / ".claude")
    return (home / ".credentials.json").is_file()


def sign_in_now(other_sign_in: bool, config_dir: Optional[str] = None) -> tuple[bool, Optional[str]]:
    """Whether Claude Code can sign in now, and the Model Services key to hand it, if any.

    ``other_sign_in``: it reported a sign-in that is no saved login (an API key or token
    in its environment or settings, a cloud provider), as last read. A saved login (of the
    config folder ``config_dir``) is checked now, so a ``claude auth login`` since is never
    overridden by the key."""
    if other_sign_in or saved_login(config_dir):
        return True, None
    key = settings_key()
    return key is not None, key


def child_env(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _NESTED_ENV}
    env.update(extra or {})
    return env


class ClaudeProcess:
    """One ``claude -p`` in stream-JSON mode."""

    def __init__(self, argv: list[str], *, cwd: Optional[str] = None, env: Optional[dict[str, str]] = None) -> None:
        self.argv = argv
        self.cwd = cwd
        self.env = env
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
        self._process = subprocess.Popen(
            self.argv, cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=child_env(self.env), text=True, encoding="utf-8", errors="replace", bufsize=1,
            **process_tree_popen_kwargs(),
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
            raise ClaudeError("Claude Code stopped", exited=True) from exc

    def control(self, request: dict, *, timeout: float = 60) -> dict:
        """Send a control request and wait for its answer."""
        request_id = f"op_{next(self._ids)}"
        answer: "queue.Queue[dict]" = queue.Queue()
        with self._answers_lock:
            self._answers[request_id] = answer
        if self.exited.is_set():
            with self._answers_lock:
                self._answers.pop(request_id, None)
            raise ClaudeError("Claude Code stopped", exited=True)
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


def read_listing(binary: str) -> dict:
    """What Claude Code offers, from its ``initialize`` answer; no turn runs."""
    import tempfile
    process = ClaudeProcess(stream_args(binary), cwd=tempfile.gettempdir())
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
