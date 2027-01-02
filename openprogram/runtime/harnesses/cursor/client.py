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
it; on Windows ``%LOCALAPPDATA%\\cursor-agent``). On Windows it is a batch file
beside the ``node.exe`` and ``index.js`` it runs, which are started directly
(:func:`command`): a batch file cuts a message at its first line break. Its
sign-in is its own (``cursor-agent login``) or ``CURSOR_API_KEY``; a run without
either shows a "Press any key to sign in" screen, which is never answered here:
the run is stopped and the turn says to sign in.
"""
from __future__ import annotations

import contextlib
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
from typing import Any, Optional

from openprogram.runtime.harnesses import launch
from openprogram.runtime.harnesses.failure import not_started
from openprogram.state.files.text_encoding import read_text

#: The models a turn can ask for (``--model``); the first, Auto, is Cursor's own choice.
MODELS = (
    {"id": "auto", "label": "Auto", "default": True, "provider": "cursor",
     "efforts": [], "default_effort": None, "images": False, "personality": False},
    {"id": "sonnet-4", "label": "Claude Sonnet 4", "default": False, "provider": "anthropic",
     "efforts": [], "default_effort": None, "images": False, "personality": False},
    {"id": "sonnet-4-thinking", "label": "Claude Sonnet 4 Thinking", "default": False, "provider": "anthropic",
     "efforts": [], "default_effort": None, "images": False, "personality": False},
    {"id": "gpt-5", "label": "GPT-5", "default": False, "provider": "openai",
     "efforts": [], "default_effort": None, "images": False, "personality": False},
)
#: How long a Stop waits for the process to end before it is killed.
STOP_GRACE_SECONDS = 3.0
_MISSING_SECONDS = 300.0


class CursorError(Exception):
    def __init__(self, message: str, *, signed_out: bool = False, zh: str = "") -> None:
        super().__init__(message)
        self.zh = zh
        self.signed_out = signed_out


# -- the program ------------------------------------------------------------

def _login_shell_which(name: str) -> Optional[str]:
    """Locate ``name`` on the person's cached login shell PATH: an app started from the Dock gets a short PATH."""
    from openprogram.runtime.harnesses.claude_code.client import which_in_login_shell
    return which_in_login_shell(name)


_found: tuple[Optional[str], float] = (None, 0.0)


def binary_path() -> Optional[str]:
    """The ``cursor-agent`` to run, or None when this computer has none; a miss is looked
    for again after a while."""
    from openprogram.runtime.harnesses.claude_code.client import login_path_unchanged_since
    global _found
    configured = os.environ.get("CURSOR_AGENT_BINARY")
    if configured:
        return configured if Path(configured).is_file() else None
    path, at = _found
    if login_path_unchanged_since(at):
        if path and Path(path).is_file():
            return path
        if path is None and time.monotonic() - at < _MISSING_SECONDS:
            return None
    looked = time.monotonic()
    path = shutil.which("cursor-agent") or _login_shell_which("cursor-agent")
    if path is None:
        if sys.platform == "win32":
            local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
            local = local / "cursor-agent" / "cursor-agent.cmd"
        else:
            local = Path.home() / ".local" / "bin" / "cursor-agent"
        path = str(local) if local.is_file() else None
    _found = (path, looked)
    return path


_VERSION_FOLDER = re.compile(r"(\d{4})\.(\d{1,2})\.(\d{1,2})(?!\d)")


def command(binary: str) -> list[str]:
    """The start of the argv that runs ``binary``. Cursor's batch file runs ``node.exe`` on
    ``index.js``, both in its own folder or in the newest ``versions\\<version>`` below it."""
    if not launch.is_batch(binary):
        return [binary]
    folder = Path(binary).parent
    dated = []
    try:
        for version in (folder / "versions").iterdir():
            match = _VERSION_FOLDER.match(version.name)
            if match:
                dated.append((tuple(map(int, match.groups())), version.stat().st_mtime, version))
    except OSError:
        pass
    for place in (folder, *(version for *_, version in sorted(dated, reverse=True))):
        script, node = place / "index.js", place / "node.exe"
        if script.is_file():
            found = str(node) if node.is_file() else shutil.which("node.exe") or _login_shell_which("node.exe")
            if found:
                return [found, str(script)]
    return launch.command(binary)


def binary_version(binary: str) -> str:
    """``cursor-agent --version`` (``2025.09.18-7ae6800``), which needs no sign-in."""
    return launch.ask_version(binary, _ask_version)


def _ask_version(binary: str) -> str:
    from openprogram.host._platform.process_ownership import run_with_deadline
    try:
        out = run_with_deadline([*command(binary), "--version"], text=True, errors="replace", timeout=20,
                                stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    match = re.search(r"\d{4}\.\d{1,2}\.\d{1,2}(?:-[0-9a-f]+)?|\d+\.\d+\.\d+", out or "")
    return match.group(0) if match else ""


def _config_dir() -> Path:
    from openprogram.state.store.session.external_import.cursor import default_homes
    return default_homes()[1]


def signed_in() -> bool:
    """Whether ``cursor-agent`` has a sign-in, from what it keeps in files: ``CURSOR_API_KEY``,
    its ``auth.json``, or the account ``cli-config.json`` names (``authInfo``, which a login
    writes on every system). On macOS the login itself is in the keychain, which is never
    looked into: one no file tells of reads as none until ``cursor-agent login`` is run again."""
    if os.environ.get("CURSOR_API_KEY"):
        return True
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
        config = json.loads(read_text(home / "cli-config.json"))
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


_ID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b|^[\w-]{8,}$", re.I)


def create_chat(binary: str, cwd: str, timeout: float = 60.0) -> str:
    """A new empty chat kept under ``cwd`` (``cursor-agent create-chat``); its id."""
    from openprogram.host._platform.process_ownership import run_with_deadline
    from openprogram.models.providers.failures.errors import no_sign_in
    try:
        out = run_with_deadline([*command(binary), "create-chat"], cwd=cwd, text=True, errors="replace",
                                timeout=timeout, stdin=subprocess.DEVNULL, env=child_env(binary))
    except subprocess.TimeoutExpired as exc:
        said = (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        if no_sign_in(said):
            raise CursorError("not signed in", signed_out=True) from exc
        raise CursorError("cursor-agent create-chat did not answer") from exc
    except OSError as exc:
        raise CursorError(**not_started("cursor-agent", exc)) from exc
    said = f"{out.stdout or ''}\n{out.stderr or ''}"
    if no_sign_in(said):
        raise CursorError("not signed in", signed_out=True)
    for line in reversed((out.stdout or "").strip().splitlines()):
        match = _ID.search(line.strip())
        if match:
            return match.group(0)
    tail = said.strip().splitlines()[-1:] if said.strip() else []
    raise CursorError("cursor-agent did not start a chat" + (f": {tail[0]}" if tail else ""),
                      zh="cursor-agent 没有开始对话" + (f"：{tail[0]}" if tail else ""))


def turn_args(binary: str, prompt: str, *, chat_id: Optional[str], model: Optional[str], force: bool) -> list[str]:
    argv = [*command(binary), "-p", "--output-format", "stream-json"]
    if chat_id:
        argv += ["--resume", chat_id]
    if model:
        argv += ["--model", model]
    if force:
        argv.append("--force")
    if prompt.startswith("-"):
        argv.append("--")  # the message is not an option
    return [*argv, prompt]


def _load_peer_bus() -> Any:
    import importlib
    from openprogram.runtime.conversation import peer_agents
    return getattr(peer_agents, "bus", None) or importlib.import_module(f"{peer_agents.__name__}.bus")


def _mint_turn_bus_env(
    env: dict[str, str],
    *,
    session_id: str = "",
    branch_id: str = "",
    turn_id: str = "",
    job_id: str = "",
) -> str:
    """Populate ephemeral Unified Bus env vars for a turn subprocess; returns minted token or ''."""
    sid = str(session_id or "").strip()
    bid = str(branch_id or "").strip()
    tid = str(turn_id or "").strip()
    jid = str(job_id or "").strip()
    req = None
    try:
        from openprogram.runtime.agent.turns.request import get_turn_request
        req = get_turn_request()
    except Exception:  # noqa: BLE001
        req = None
    if not sid:
        try:
            from openprogram.runtime.execution.run_control.binding import get_current_session_id
            sid = str(get_current_session_id() or "").strip()
        except Exception:  # noqa: BLE001
            sid = ""
    if not sid and req is not None:
        sid = str(getattr(req, "session_id", "") or "").strip()
    if not bid and req is not None:
        bid = str(getattr(req, "branch_id", "") or "").strip()
    if not tid:
        try:
            from openprogram.state.store import _current_turn_id
            tid = str(_current_turn_id.get() or "").strip()
        except Exception:  # noqa: BLE001
            tid = ""
    if not tid and req is not None:
        tid = str(getattr(req, "assistant_msg_id", "") or "").strip()
    if not jid:
        try:
            from openprogram.runtime.jobs.runner.shared import _current_job_id
            jid = str(_current_job_id.get() or "").strip()
        except Exception:  # noqa: BLE001
            jid = ""
    if not jid and req is not None:
        jid = str(getattr(req, "job_id", "") or "").strip()
    if not sid:
        return ""
    env["OPENPROGRAM_SESSION_ID"] = sid
    with contextlib.suppress(Exception):
        from openprogram.models.gateway.address import worker_base_url
        url = str(worker_base_url() or "").strip()
        if url:
            env["OPENPROGRAM_URL"] = url
    token = ""
    try:
        mint_fn = getattr(_load_peer_bus(), "mint_bus_token", None)
        if callable(mint_fn):
            token = str(mint_fn(session_id=sid, branch_id=bid, turn_id=tid, job_id=jid) or "").strip()
    except Exception:  # noqa: BLE001
        token = ""
    if token:
        env["OPENPROGRAM_BUS_TOKEN"] = token
    return token


def _revoke_turn_bus_token(token: str) -> None:
    if not token:
        return
    with contextlib.suppress(Exception):
        revoke_fn = getattr(_load_peer_bus(), "revoke_bus_token", None)
        if callable(revoke_fn):
            revoke_fn(token)


class Run:
    """One ``cursor-agent -p`` of ``binary``: its JSON lines read as they come; Stop ends it."""

    def __init__(
        self,
        argv: list[str],
        *,
        binary: str,
        cwd: str,
        session_id: str = "",
        branch_id: str = "",
        turn_id: str = "",
        job_id: str = "",
    ) -> None:
        from openprogram.host._platform.process_ownership import process_tree_popen_kwargs
        self._bus_lock = threading.Lock()
        self._bus_token = ""
        env = child_env(binary)  # argv may start with the node.exe behind a batch file
        self._bus_token = _mint_turn_bus_env(
            env, session_id=session_id, branch_id=branch_id, turn_id=turn_id, job_id=job_id,
        )
        started = False
        try:
            self.proc = subprocess.Popen(
                launch.start_argv(argv, env), cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, **process_tree_popen_kwargs())
            self.lines: "queue.Queue[Optional[str]]" = queue.Queue()
            self.said: deque[str] = deque(maxlen=40)  # what it wrote that was not JSON, stderr too
            self.partial = ""  # the line being written: a screen waiting for a key ends none
            self._threads = [threading.Thread(target=self._read_out, daemon=True, name="cursor-agent-out"),
                             threading.Thread(target=self._read_err, daemon=True, name="cursor-agent-err")]
            for thread in self._threads:
                thread.start()
            started = True
        except (OSError, launch.CommandLineError) as exc:
            raise CursorError(**not_started("cursor-agent", exc)) from exc
        finally:
            if not started:
                self._revoke_bus_token()

    def _revoke_bus_token(self) -> None:
        lock = getattr(self, "_bus_lock", None)
        if lock is None:
            return
        with lock:
            token = self._bus_token
            self._bus_token = ""
        if token:
            _revoke_turn_bus_token(token)

    def __enter__(self) -> "Run":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        try:
            self.stop()
        finally:
            self._revoke_bus_token()

    def __del__(self) -> None:
        self._revoke_bus_token()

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
            if self.proc.poll() is not None:
                self._revoke_bus_token()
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
        exited = False
        try:
            code = self.proc.wait(timeout=timeout)
            exited = True
            return code
        except subprocess.TimeoutExpired:
            return None
        finally:
            if exited:
                self._revoke_bus_token()

    def stop(self) -> None:
        """End the run: a terminate, then a kill once it outlasts ``STOP_GRACE_SECONDS``."""
        try:
            if self.proc.poll() is not None:
                return
            self._signal(signal.SIGTERM)
            if self.wait(STOP_GRACE_SECONDS) is None:
                self._signal(signal.SIGKILL if sys.platform != "win32" else signal.SIGTERM)
                self.wait(STOP_GRACE_SECONDS)
        finally:
            self._revoke_bus_token()

    def _signal(self, sig: int) -> None:
        try:
            if sys.platform != "win32":
                os.killpg(self.proc.pid, sig)
            else:
                from openprogram.host._platform.processes import kill_process_tree
                kill_process_tree(self.proc.pid)
        except (OSError, ProcessLookupError):
            try:
                self.proc.kill()
            except OSError:
                pass
