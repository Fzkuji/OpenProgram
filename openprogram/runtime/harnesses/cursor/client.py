"""The person's ``cursor-agent`` (Cursor's CLI), run once per turn in its print mode.

``cursor-agent -p --output-format stream-json [--resume <chat id>] [--model <m>]
[--force] "<prompt>"`` answers one message in a chat and writes JSON lines
(Cursor's docs, cli/reference/output-format): ``system`` ``init`` with the
chat's ``session_id``, the ``user`` message, ``assistant`` text, ``thinking``,
``tool_call`` ``started`` / ``completed`` (the call keyed by its kind,
``shellToolCall``, ``readToolCall`` …, with ``args`` and ``result``), and a
closing ``result``. ``cursor-agent create-chat`` prints the id of a new empty
chat. A chat is kept under the folder it runs in, so a turn runs in the chat's
folder (magpie resumes one as ``cd <folder> && cursor-agent --resume <id>``).

Which ``cursor-agent``: ``CURSOR_AGENT_BINARY``, else ``cursor-agent`` on PATH,
in the person's login shell, or in ``~/.local/bin`` (where its installer puts
it). Its sign-in is its own (``cursor-agent login``) or ``CURSOR_API_KEY``; a
run without either shows a "Press any key to sign in" screen, which is never
answered here: the run is stopped and the turn says to sign in.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Optional

#: The models a turn can ask for (``--model``); the first, Auto, is Cursor's own choice.
MODELS = (
    {"id": "auto", "label": "Auto", "default": True},
    {"id": "sonnet-4", "label": "Claude Sonnet 4"},
    {"id": "sonnet-4-thinking", "label": "Claude Sonnet 4 Thinking"},
    {"id": "gpt-5", "label": "GPT-5"},
)
#: What a run with no sign-in prints instead of answering.
_SIGN_IN = re.compile(r"press any key to sign in|not (?:logged|signed) in|not authenticated|"
                      r"run [`']?cursor-agent login|authentication required", re.I)
SIGN_IN_MESSAGE = "Cursor is not signed in. Run `cursor-agent login` in a terminal, then send the message again."
#: How long a Stop waits for the process to end before it is killed.
STOP_GRACE_SECONDS = 3.0
_MISSING_SECONDS = 300.0


class CursorError(Exception):
    def __init__(self, message: str, *, signed_out: bool = False) -> None:
        super().__init__(message)
        self.signed_out = signed_out


# -- the program ------------------------------------------------------------

def _login_shell_which(name: str) -> Optional[str]:
    """``command -v name`` in the person's login shell: an app started from the Dock gets a short PATH."""
    shell = os.environ.get("SHELL")
    if sys.platform == "win32" or not shell:
        return None
    try:
        out = subprocess.run([shell, "-lic", f"command -v {name}"], capture_output=True, text=True,
                             timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in reversed((out.stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("/") and os.access(line, os.X_OK):
            return line
    return None


_found: tuple[Optional[str], float] = (None, 0.0)


def binary_path() -> Optional[str]:
    """The ``cursor-agent`` to run, or None when this computer has none; a miss is looked
    for again after a while."""
    global _found
    configured = os.environ.get("CURSOR_AGENT_BINARY")
    if configured:
        return configured if Path(configured).is_file() else None
    path, at = _found
    if path and Path(path).is_file():
        return path
    if at and path is None and time.monotonic() - at < _MISSING_SECONDS:
        return None
    path = shutil.which("cursor-agent") or _login_shell_which("cursor-agent")
    if path is None:
        local = Path.home() / ".local" / "bin" / "cursor-agent"
        path = str(local) if local.is_file() else None
    _found = (path, time.monotonic())
    return path


def binary_version(binary: str) -> str:
    """``cursor-agent --version`` (``2025.09.18-7ae6800``), which needs no sign-in."""
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=20,
                             stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    match = re.search(r"\d{4}\.\d{1,2}\.\d{1,2}(?:-[0-9a-f]+)?|\d+\.\d+\.\d+", out or "")
    return match.group(0) if match else ""


def _config_dir() -> Path:
    from openprogram.state.store.session.external_import.cursor import default_homes
    return default_homes()[1]


_SIGNED_IN_CACHE_SECONDS = 15.0
_signed_in_lock = threading.Lock()
_signed_in_cache: tuple[float, bool] | None = None


def clear_signed_in_cache() -> None:
    """Drop cached ``signed_in()`` state."""
    global _signed_in_cache
    with _signed_in_lock:
        _signed_in_cache = None


def signed_in() -> bool:
    """Whether ``cursor-agent`` has a sign-in, looked at without running it: ``CURSOR_API_KEY``,
    its keychain item's presence on macOS, its ``auth.json``, or the account its config names.
    No credential's value is read."""
    global _signed_in_cache
    if os.environ.get("CURSOR_API_KEY"):
        return True
    now = time.monotonic()
    with _signed_in_lock:
        if _signed_in_cache is not None and now - _signed_in_cache[0] < _SIGNED_IN_CACHE_SECONDS:
            return _signed_in_cache[1]
    result = _signed_in_uncached()
    with _signed_in_lock:
        _signed_in_cache = (now, result)
    return result


def _signed_in_uncached() -> bool:
    if sys.platform == "darwin":
        try:
            # Without -w: whether the item exists, not its value.
            if subprocess.run(["security", "find-generic-password", "-s", "cursor-access-token"],
                              capture_output=True, timeout=5).returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    home = _config_dir()
    if sys.platform == "win32":
        auth = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "Cursor" / "auth.json"
    elif sys.platform == "darwin":
        auth = home / "auth.json"
    else:
        auth = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "cursor" / "auth.json"
    if auth.is_file():
        return True
    try:
        config = json.loads((home / "cli-config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(config, dict) and bool(config.get("authInfo"))


def child_env(binary: str) -> dict[str, str]:
    """The environment a run gets: this one, with the binary's folder on PATH (an app
    started from the Dock gets a short one)."""
    env = dict(os.environ)
    folder = str(Path(binary).parent)
    path = env.get("PATH", "")
    if folder not in path.split(os.pathsep):
        env["PATH"] = os.pathsep.join([folder, path]) if path else folder
    return env


def signs_in(text: str) -> bool:
    """Whether ``text`` is the screen a run without sign-in shows."""
    return bool(_SIGN_IN.search(text or ""))


_ID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b|^[\w-]{8,}$", re.I)


def create_chat(binary: str, cwd: str, timeout: float = 60.0) -> str:
    """A new empty chat kept under ``cwd`` (``cursor-agent create-chat``); its id."""
    try:
        out = subprocess.run([binary, "create-chat"], cwd=cwd, capture_output=True, text=True, timeout=timeout,
                             stdin=subprocess.DEVNULL, env=child_env(binary))
    except subprocess.TimeoutExpired as exc:
        said = (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        if signs_in(said):
            raise CursorError(SIGN_IN_MESSAGE, signed_out=True) from exc
        raise CursorError("cursor-agent create-chat did not answer") from exc
    except OSError as exc:
        raise CursorError(f"cursor-agent did not start: {exc}") from exc
    said = f"{out.stdout or ''}\n{out.stderr or ''}"
    if signs_in(said):
        raise CursorError(SIGN_IN_MESSAGE, signed_out=True)
    for line in reversed((out.stdout or "").strip().splitlines()):
        match = _ID.search(line.strip())
        if match:
            return match.group(0)
    tail = said.strip().splitlines()[-1:] if said.strip() else []
    raise CursorError("cursor-agent did not start a chat" + (f": {tail[0]}" if tail else ""))


def turn_args(binary: str, prompt: str, *, chat_id: Optional[str], model: Optional[str], force: bool) -> list[str]:
    argv = [binary, "-p", "--output-format", "stream-json"]
    if chat_id:
        argv += ["--resume", chat_id]
    if model:
        argv += ["--model", model]
    if force:
        argv.append("--force")
    if prompt.startswith("-"):
        argv.append("--")  # the message is not an option
    return [*argv, prompt]


class Run:
    """One ``cursor-agent -p``: its JSON lines read as they come; Stop ends it."""

    def __init__(self, argv: list[str], *, cwd: str) -> None:
        try:
            self.proc = subprocess.Popen(
                argv, cwd=cwd, env=child_env(argv[0]), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=sys.platform != "win32")
        except OSError as exc:
            raise CursorError(f"cursor-agent did not start: {exc}") from exc
        self.lines: "queue.Queue[Optional[str]]" = queue.Queue()
        self.said: deque[str] = deque(maxlen=40)  # what it wrote that was not JSON, stderr too
        self.partial = ""  # the line being written: a screen waiting for a key ends none
        self._threads = [threading.Thread(target=self._read_out, daemon=True, name="cursor-agent-out"),
                         threading.Thread(target=self._read_err, daemon=True, name="cursor-agent-err")]
        for thread in self._threads:
            thread.start()

    def _read_out(self) -> None:
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        pending = b""
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                break
            pending += chunk
            *whole, pending = pending.split(b"\n")
            for raw in whole:
                self.lines.put(raw.decode("utf-8", "replace"))
            self.partial = pending[-4096:].decode("utf-8", "replace")
        if pending.strip():
            self.lines.put(pending.decode("utf-8", "replace"))
        self.partial = ""
        self.lines.put(None)

    def _read_err(self) -> None:
        assert self.proc.stderr is not None
        for raw in self.proc.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                self.said.append(line)

    def next_event(self, timeout: float) -> tuple[Optional[dict], bool]:
        """The next JSON line as a dict (None when the wait ran out or the line was no
        event), and whether its output ended."""
        try:
            line = self.lines.get(timeout=timeout)
        except queue.Empty:
            return None, False
        if line is None:
            return None, True
        line = line.strip()
        if not line:
            return None, False
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            self.said.append(line)
            return None, False
        return (event if isinstance(event, dict) else None), False

    def tail(self) -> str:
        return "\n".join([*self.said, self.partial]).strip()

    def wait(self, timeout: float = 10.0) -> Optional[int]:
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def stop(self) -> None:
        """End the run: a terminate, then a kill once it outlasts ``STOP_GRACE_SECONDS``."""
        if self.proc.poll() is not None:
            return
        self._signal(signal.SIGTERM)
        if self.wait(STOP_GRACE_SECONDS) is None:
            self._signal(signal.SIGKILL if sys.platform != "win32" else signal.SIGTERM)
            self.wait(STOP_GRACE_SECONDS)

    def _signal(self, sig: int) -> None:
        try:
            if sys.platform != "win32":
                os.killpg(self.proc.pid, sig)
            elif sig == signal.SIGTERM:
                self.proc.terminate()
        except (OSError, ProcessLookupError):
            try:
                self.proc.kill()
            except OSError:
                pass
