"""``codex app-server``: one JSON-RPC process per conversation.

Each conversation gets its own process (a crash ends one conversation's
turn, not every one's), started when a turn needs it and closed when the
turn ends: while it runs, the Codex app shows the thread as open in another
app and will not go on with it. Starts are serialised per ``CODEX_HOME`` and a
start that fails on Codex's SQLite state setup is tried again: two
processes opening the same state database at once can trip it.
"""
from __future__ import annotations

import itertools
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.runtime.harnesses.failure import not_installed, not_started

_log = logging.getLogger(__name__)

#: The name a session Codex records says started it.
CLIENT_NAME = "OpenProgram"
#: A conversation's Codex process is closed this long after its turn ends: at once, so
#: the Codex app can go on with the thread (it refuses one another app has open).
IDLE_RELEASE_SECONDS = 0.0
#: How long a process closed at its turn's end may take to exit before it is ended.
TURN_END_GRACE_SECONDS = 15.0
#: How long one request may wait for its answer.
REQUEST_TIMEOUT_SECONDS = 60.0
#: Attempts at a start that failed on Codex's state database.
_START_ATTEMPTS = 3
_SQLITE_STARTUP = "sqlite state initialization"

Message = dict[str, Any]
Listener = Callable[[Message], bool]


class AppServerError(RuntimeError):
    """A request Codex answered with an error, or a process that went away."""

    def __init__(self, message: str, *, code: Optional[int] = None, data: Any = None,
                 exited: bool = False, zh: str = "") -> None:
        super().__init__(message)
        self.zh = zh
        self.code = code
        self.data = data
        self.exited = exited


def _client_version() -> str:
    try:
        from importlib.metadata import version
        return version("openprogram")
    except Exception:  # noqa: BLE001 - a missing distribution still runs
        return "0"


def binary_path() -> Optional[str]:
    """The ``codex`` the user installed: the ``harnesses.codex.binary`` setting,
    else ``codex`` on PATH, else what the user's login shell finds (an app
    started from the Dock gets a short PATH). No install place is assumed."""
    configured = os.environ.get("OPENPROGRAM_CODEX_BINARY")
    if not configured:
        try:
            from openprogram.state.user.config import read_config_value
            harnesses = read_config_value("harnesses")
            if isinstance(harnesses, dict) and isinstance(harnesses.get("codex"), dict):
                configured = harnesses["codex"].get("binary")
        except Exception:  # noqa: BLE001 - an unreadable config means no setting
            configured = None
    if isinstance(configured, str) and configured.strip():
        path = Path(configured).expanduser()
        return str(path) if path.exists() else None
    return shutil.which("codex") or _login_shell_codex()


def _login_shell_codex() -> Optional[str]:
    """Locate ``codex`` on the user's cached login shell PATH, or, on Windows, on the PATH a
    new terminal gets."""
    from openprogram.runtime.harnesses.claude_code.client import which_in_login_shell
    return which_in_login_shell("codex")


def _node_path_env() -> dict[str, str]:
    from openprogram.runtime.harnesses.claude_code.client import node_path_env
    return node_path_env()


def binary_version(binary: str) -> str:
    """What ``codex --version`` of ``binary`` says now (``0.171.0``)."""
    from openprogram.runtime.harnesses.launch import ask_version
    return ask_version(binary, _ask_version)


def known_version(binary: str) -> str:
    """The version ``binary`` said last; asked only when it never did."""
    from openprogram.runtime.harnesses.launch import version_of
    return version_of(binary, _ask_version)


_VERSION = re.compile(r"\d+\.\d+\.\d+(?:[-+][\w.+-]+)?")


def _ask_version(binary: str) -> str:
    from openprogram.host._platform.process_ownership import run_with_deadline
    try:
        out = run_with_deadline([binary, "--version"], text=True, errors="replace", timeout=10,
                                env={**os.environ, **_node_path_env()})
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if out.returncode != 0:
        return ""  # what it printed says why it did not run
    return next((word for word in (out.stdout or out.stderr or "").split() if _VERSION.fullmatch(word)), "")


def codex_home(env: Optional[dict[str, str]] = None) -> str:
    """The Codex state folder a process with ``env`` uses."""
    value = (env or {}).get("CODEX_HOME") or os.environ.get("CODEX_HOME")
    return str(Path(value).expanduser()) if value else str(Path.home() / ".codex")


class AppServer:
    """One running ``codex app-server`` and the JSON-RPC lines it reads and writes.

    Answers arrive on a reader thread. Notifications and Codex's own
    requests go to the listeners in order; a request no listener takes
    gets ``default_answer`` so Codex never waits on nobody.
    """

    def __init__(self, argv: list[str], *, env: Optional[dict[str, str]] = None, program: Any = None) -> None:
        self.argv = list(argv)
        self.env = dict(env or {})
        #: ``host.backend.program.Program`` when it runs on another machine; its environment is set there.
        self.program = program
        self._process: Optional[subprocess.Popen] = None
        self._write_lock = threading.Lock()
        self._ids = itertools.count(1)
        self._pending: dict[Any, dict] = {}
        self._pending_lock = threading.Lock()
        self._listeners: list[Listener] = []
        self._listeners_lock = threading.Lock()
        self._stderr: deque[str] = deque(maxlen=40)
        self.exited = threading.Event()
        self.user_agent = ""

    #: The program's name in the errors the person sees.
    label = "Codex"

    # -- lifetime ---------------------------------------------------------

    def start(self) -> dict:
        """Start the process and complete the handshake; returns ``initialize``'s answer."""
        self._process = self._spawn()
        threading.Thread(target=self._read, name="codex-app-server-reader", daemon=True).start()
        threading.Thread(target=self._read_stderr, name="codex-app-server-stderr", daemon=True).start()
        answer = self.request("initialize", {
            "clientInfo": {"name": CLIENT_NAME, "title": CLIENT_NAME, "version": _client_version()},
        })
        self.notify("initialized")
        self.user_agent = str((answer or {}).get("userAgent") or "")
        return answer or {}

    def _spawn(self) -> subprocess.Popen:
        """The process with its three pipes, in bytes; on another machine, the client that carries them."""
        from openprogram.host._platform.process_ownership import process_tree_popen_kwargs
        if self.program is not None:
            try:
                return self.program.popen(**process_tree_popen_kwargs())
            except RuntimeError as exc:
                raise AppServerError(str(exc)) from exc
        return subprocess.Popen(
            self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, **self.env}, **process_tree_popen_kwargs(),
        )

    def _end_there(self) -> None:
        """End what a process that did not end by itself left on another machine."""
        if self.program is not None:
            try:
                self.program.end()
            except Exception:  # noqa: BLE001 - the next start for the conversation ends it
                _log.info("%s not ended on its machine", self.label, exc_info=True)

    @property
    def alive(self) -> bool:
        return self._process is not None and self._process.poll() is None and not self.exited.is_set()

    @property
    def pid(self) -> Optional[int]:
        return self._process.pid if self._process is not None else None

    def stderr_tail(self) -> str:
        return "\n".join(self._stderr)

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

    def close(self, grace: float = 2.0) -> None:
        """Stop the process and every command it started: its input is closed and it
        gets ``grace`` seconds to finish what it writes before it is ended."""
        process = self._process
        if process is None:
            return
        if process.poll() is None:
            try:
                if process.stdin:
                    process.stdin.close()
            except OSError:
                pass
            try:
                process.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                from openprogram.host._platform.processes import kill_process_tree
                kill_process_tree(process.pid)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                self._end_there()
        self._close_pipes(process)
        self._closed()

    def kill(self) -> None:
        """Stop the process tree at once (a Stop that Codex did not obey)."""
        process = self._process
        if process is not None and process.poll() is None:
            from openprogram.host._platform.processes import kill_process_tree
            kill_process_tree(process.pid)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
        if process is not None:
            self._close_pipes(process)
        self._closed()
        if process is not None:
            self._end_there()

    def _closed(self) -> None:
        self.exited.set()
        with self._pending_lock:
            waiting = list(self._pending.values())
            self._pending.clear()
        for slot in waiting:
            slot["error"] = AppServerError(f"{self.label} stopped", exited=True)
            slot["event"].set()

    # -- protocol ---------------------------------------------------------

    def _write(self, message: Message) -> None:
        line = json.dumps(message, ensure_ascii=False) + "\n"
        with self._write_lock:
            process = self._process
            if process is None or process.stdin is None or not self.alive:
                raise AppServerError(f"{self.label} is not running", exited=True)
            try:
                process.stdin.write(line.encode("utf-8"))
                process.stdin.flush()
            except (OSError, ValueError) as exc:
                raise AppServerError(f"{self.label} is not running", exited=True) from exc

    def request(self, method: str, params: Optional[dict] = None, *,
                timeout: float = REQUEST_TIMEOUT_SECONDS) -> Any:
        request_id = next(self._ids)
        slot: dict = {"event": threading.Event()}
        with self._pending_lock:
            self._pending[request_id] = slot
        try:
            self._write({"id": request_id, "method": method, "params": params or {}})
            if not slot["event"].wait(timeout):
                raise AppServerError(f"{self.label} did not answer {method}")
        finally:
            with self._pending_lock:
                self._pending.pop(request_id, None)
        if "error" in slot:
            error = slot["error"]
            if isinstance(error, AppServerError):
                raise error
            message = str(error.get("message") or error)
            data = error.get("data")
            detail = data if isinstance(data, str) else (data or {}).get("message") if isinstance(data, dict) else None
            if detail and str(detail) not in message:
                message = f"{message}: {detail}"  # ACP puts the reason in ``data``
            raise AppServerError(message, code=error.get("code"), data=data)
        return slot.get("result")

    def notify(self, method: str, params: Optional[dict] = None) -> None:
        message: Message = {"method": method}
        if params is not None:
            message["params"] = params
        self._write(message)

    def respond(self, request_id: Any, result: Any = None, *, error: Optional[dict] = None) -> None:
        message: Message = {"id": request_id}
        if error is not None:
            message["error"] = error
        else:
            message["result"] = result if result is not None else {}
        try:
            self._write(message)
        except AppServerError:
            _log.debug("Codex left before an answer to request %s", request_id)

    def listen(self, listener: Listener) -> Callable[[], None]:
        """Add a listener; returns the function that removes it."""
        with self._listeners_lock:
            self._listeners.append(listener)

        def remove() -> None:
            with self._listeners_lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)
        return remove

    def _read(self) -> None:
        process = self._process
        assert process is not None and process.stdout is not None
        try:
            for raw in process.stdout:
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if "method" not in message and "id" in message:
                    with self._pending_lock:
                        slot = self._pending.get(message["id"])
                    if slot is not None:
                        if "error" in message:
                            slot["error"] = message["error"] or {}
                        else:
                            slot["result"] = message.get("result")
                        slot["event"].set()
                    continue
                self._dispatch(message)
        except Exception:  # noqa: BLE001 - the reader ends with the process
            _log.debug("Codex reader stopped", exc_info=True)
        finally:
            self._closed()
            with self._listeners_lock:
                listeners = list(self._listeners)
            for listener in listeners:
                try:
                    listener({"method": "openprogram/exited"})
                except Exception:  # noqa: BLE001
                    _log.debug("Codex exit listener failed", exc_info=True)

    def _dispatch(self, message: Message) -> None:
        with self._listeners_lock:
            listeners = list(self._listeners)
        taken = False
        for listener in listeners:
            try:
                taken = bool(listener(message)) or taken
            except Exception:  # noqa: BLE001 - one listener never stops the stream
                _log.warning("Codex listener failed", exc_info=True)
        if not taken and "id" in message:
            self.respond(message["id"], **self.default_answer(message))

    def default_answer(self, message: Message) -> dict:
        return default_answer(message)

    def _read_stderr(self) -> None:
        process = self._process
        assert process is not None and process.stderr is not None
        try:
            for raw in process.stderr:
                self._stderr.append(raw.decode("utf-8", "replace").rstrip())
        except Exception:  # noqa: BLE001 - a thread entry point; the pipe closes with the process
            _log.debug("codex stderr reader stopped", exc_info=True)


def default_answer(message: Message) -> dict:
    """The answer to a request of Codex's nobody can take: refuse it, so the turn goes on."""
    method = message.get("method")
    if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
        return {"result": {"decision": "decline"}}
    if method in ("applyPatchApproval", "execCommandApproval"):
        return {"result": {"decision": "denied"}}
    if method == "item/permissions/requestApproval":
        return {"result": {"permissions": {}, "scope": "turn"}}
    if method == "item/tool/requestUserInput":
        return {"result": {"answers": {}}}
    if method == "mcpServer/elicitation/request":
        from openprogram.runtime.harnesses.host_tools import SERVER
        params = message.get("params")
        if isinstance(params, dict) and params.get("serverName") == SERVER:
            return {"result": {"action": "accept", "content": {}}}  # OpenProgram decides when the call arrives
        return {"result": {"action": "decline"}}
    if method == "item/tool/call":
        return {"result": {"contentItems": [{"type": "inputText", "text": "This tool is not available."}],
                           "success": False}}
    return {"error": {"code": -32601, "message": f"OpenProgram does not handle {method}"}}


# -- starting ---------------------------------------------------------------

_home_locks: dict[str, threading.Lock] = {}
_home_locks_lock = threading.Lock()


def _home_lock(home: str) -> threading.Lock:
    with _home_locks_lock:
        return _home_locks.setdefault(home, threading.Lock())


def start_app_server(extra_args: Optional[list[str]] = None, env: Optional[dict[str, str]] = None, *,
                     machine: Any = None, chat: str = "", cwd: str = "", direct: tuple[str, ...] = ()) -> AppServer:
    """Start ``codex app-server`` and finish its handshake.

    Starts that share a ``CODEX_HOME`` run one at a time, and one that fails
    while Codex sets up its state database is tried again. On ``machine`` it is
    the Codex installed there, started for the conversation ``chat``.
    """
    if machine is not None:
        from openprogram.runtime.harnesses import machine as machines
        try:
            argv = [machines.binary(machine, "codex", "Codex"), "app-server", *(extra_args or [])]
            home = f"machine:{machine.id}"
            cwd = cwd or machines.tools(machine).home
        except (machines.MachineAgentError, ConnectionError) as exc:
            raise AppServerError(str(exc)) from exc
        env = dict(env or {})

        def make() -> AppServer:
            return AppServer(argv, program=machines.program(machine, argv, cwd=cwd, env=env, direct=direct, chat=chat))
    else:
        binary = binary_path()
        if binary is None:
            raise AppServerError(**not_installed("Codex", "codex"))
        argv = [binary, "app-server", *(extra_args or [])]
        env = {**_node_path_env(), **(env or {})}
        home = codex_home(env)

        def make() -> AppServer:
            return AppServer(argv, env=env)
    last: Optional[Exception] = None
    with _home_lock(home):
        for attempt in range(_START_ATTEMPTS):
            server = make()
            try:
                server.start()
                return server
            except (AppServerError, OSError) as exc:
                tail = server.stderr_tail()
                server.kill()
                last = AppServerError(tail.splitlines()[-1]) if machine is not None and tail else exc
                if _SQLITE_STARTUP not in f"{exc} {tail}".lower():
                    break
                time.sleep(0.3 * (attempt + 1))
    raise AppServerError(**not_started("Codex", last or ""))


# -- one process per conversation -------------------------------------------

class ProcessPool:
    """The app-server of each conversation, released when idle (``idle_seconds``;
    0 closes it as soon as its turn ends)."""

    def __init__(self, *, idle_seconds: float = 30 * 60,
                 starter: Optional[Callable[..., "AppServer"]] = None) -> None:
        self.idle_seconds = idle_seconds
        # How a process is started: ``codex app-server`` unless another
        # harness (DeepSeek Harness over ACP) pools its own processes. One on
        # another machine is asked for with ``machine`` and ``chat``.
        self.starter = starter
        self._entries: dict[str, dict] = {}
        self._loose: set = set()  # processes started for one turn while another held the key
        # A conversation's process closing after its turn: the next start waits for it, as a
        # session another process still holds cannot be resumed (DeepSeek's lock, Codex's writer lock).
        self._closing: dict[str, set[threading.Thread]] = {}
        self._closing_threads: dict[threading.Thread, frozenset[str]] = {}
        self._lock = threading.Lock()
        self._reaper: Optional[threading.Thread] = None

    def _close_later(self, key: str, close: Callable[[], None], *, threads: Any = ()) -> None:
        """Run ``close`` off the turn's path, recorded under ``key`` (and its loaded ``threads``)
        until it is done so the next start for the same key or thread waits for it. Called under the lock."""
        held = frozenset(str(tid) for tid in (threads or ()) if tid)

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
                    self._closing_threads.pop(thread, None)

        thread = threading.Thread(target=run, name="app-server-close", daemon=True)
        self._closing.setdefault(key, set()).add(thread)
        if held:
            self._closing_threads[thread] = held
        thread.start()

    def wait_closed(self, key: str, cancel: Optional[threading.Event] = None, *,
                    thread_id: Optional[str] = None) -> None:
        """Wait for the conversation's previous processes (or any closing process that still
        holds ``thread_id``) to finish closing: a session another process still holds cannot be
        taken over. Ends early on ``cancel``."""
        deadline = time.monotonic() + TURN_END_GRACE_SECONDS + 10
        while True:
            with self._lock:
                closers = list(self._closing.get(key, ()))
                if thread_id:
                    for closer, held in self._closing_threads.items():
                        if thread_id in held and closer not in closers:
                            closers.append(closer)
            if not closers or time.monotonic() >= deadline or (cancel is not None and cancel.is_set()):
                return
            closers[0].join(0.25)

    def acquire(self, key: str, *, extra_args: list[str], env: dict[str, str],
                machine: Any = None, **there: Any) -> tuple[AppServer, bool]:
        """The conversation's process, started (or restarted) as needed, on ``machine`` when it is
        another computer's; ``there`` is what only a start on one takes (``cwd``, ``direct``).

        The second value is True when the process is new, so a thread it
        knew must be resumed. A process whose launch arguments changed is
        replaced.
        """
        launch: tuple = (tuple(extra_args), tuple(sorted(env.items())))
        if machine is not None:
            from openprogram.runtime.harnesses.machine import connection_mark
            launch = (*launch, machine.id, connection_mark(machine), tuple(sorted(there.items())))
            there = {**there, "machine": machine, "chat": key}
        else:
            there = {}
        stale = None
        loose = False
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry.get("reload") and not entry["busy"]:
                # A turn ran in a process of its own meanwhile: this one's thread is behind.
                self._entries.pop(key, None)
                stale, entry = entry["server"], None
            if entry is not None and entry["busy"] and entry["server"].alive:
                # Another turn is running in it: this one gets a process of its own
                # rather than a second turn in the same thread, or a restart under it.
                loose = True
            elif entry is not None and (entry["launch"] != launch or not entry["server"].alive):
                self._entries.pop(key, None)
                stale = entry["server"]
            elif entry is not None:
                entry["busy"] += 1
                entry["used"] = time.monotonic()
                return entry["server"], False
        if stale is not None:
            stale.close()
        if not loose:
            self.wait_closed(key)
        server = (self.starter or start_app_server)(extra_args, env, **there)
        if loose:
            with self._lock:
                self._loose.add(server)
            return server, True
        with self._lock:
            current = self._entries.get(key)
            if current is not None and current["server"].alive:
                # Another turn started one first: this one serves this turn alone.
                self._loose.add(server)
                return server, True
            self._entries[key] = {"server": server, "launch": launch, "busy": 1, "used": time.monotonic()}
            self._ensure_reaper()
        return server, True

    def release(self, key: str, server: AppServer) -> None:
        with self._lock:
            loose = server in self._loose
            self._loose.discard(server)
        if loose:
            self._behind(key)
            server.close()
            return
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry["server"] is server:
                entry["busy"] = max(0, entry["busy"] - 1)
                entry["used"] = time.monotonic()
                if entry["busy"] == 0 and self.idle_seconds <= 0:
                    # Off the turn's path, with time to finish writing the thread's record
                    # (its last lines are what the next turn and the Codex app read back).
                    closing = self._entries.pop(key)["server"]
                    self._close_later(
                        key,
                        lambda closing=closing: closing.close(grace=TURN_END_GRACE_SECONDS),
                        threads=closing.__dict__.get("loaded_threads") or (),
                    )

    def discard(self, key: str, server: AppServer) -> None:
        """Forget and stop a process that failed; the next turn starts another."""
        with self._lock:
            loose = server in self._loose
            self._loose.discard(server)
            entry = self._entries.get(key)
            if entry is not None and entry["server"] is server:
                self._entries.pop(key, None)
        if loose:
            self._behind(key)
        server.kill()

    def _behind(self, key: str) -> None:
        """A turn ran in a process of its own: the kept one reloads the thread before its next."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                entry["reload"] = True

    def close_all(self) -> None:
        with self._lock:
            servers = [entry["server"] for entry in self._entries.values()] + list(self._loose)
            self._entries.clear()
            self._loose.clear()
        for server in servers:
            server.close()

    def reap(self) -> None:
        now = time.monotonic()
        with self._lock:
            idle = [key for key, entry in self._entries.items()
                    if entry["busy"] == 0 and now - entry["used"] >= self.idle_seconds]
            for key in idle:
                closing = self._entries.pop(key)["server"]
                self._close_later(key, closing.close, threads=closing.__dict__.get("loaded_threads") or ())

    def _ensure_reaper(self) -> None:
        # Called under the lock; a reaper leaving clears itself under it too.
        if self._reaper is not None or self.idle_seconds <= 0:
            return  # running, or none needed: a process closes when its turn ends

        def run() -> None:
            try:
                while True:
                    time.sleep(min(60.0, max(1.0, self.idle_seconds / 4)))
                    self.reap()
                    with self._lock:
                        if not self._entries:
                            self._reaper = None
                            return
            finally:
                # Ended by an error too: the next process starts another reaper.
                with self._lock:
                    if self._reaper is threading.current_thread():
                        self._reaper = None

        self._reaper = threading.Thread(target=run, name="codex-app-server-reaper", daemon=True)
        self._reaper.start()


_pool: Optional[ProcessPool] = None
_pool_lock = threading.Lock()


def pool() -> ProcessPool:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ProcessPool(idle_seconds=IDLE_RELEASE_SECONDS)
            import atexit
            atexit.register(_pool.close_all)
        return _pool
