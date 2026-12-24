"""Cross-Node Streaming Multiplayer PTY Manager (POSIX PTY, Windows pseudo console, DLP scrubbing, instant revocation)."""
from __future__ import annotations

import asyncio
import codecs
from collections import deque
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Callable
import uuid

if sys.platform != "win32":
    import fcntl
    import pty
    import termios
else:  # pragma: no cover - Windows runtime guard
    fcntl = None  # type: ignore[assignment]
    pty = None  # type: ignore[assignment]
    termios = None  # type: ignore[assignment]

from openprogram.host._platform.process_ownership import ProcessTreeOwner
from openprogram.host._platform.terminal import interactive_pty_available
from openprogram.operations.mesh.remote_ops import (
    _resolve_local_project_root,
    _scrub_dlp,
    _scrubbed_exec_env,
    _windows_program,
)
from openprogram.state.mesh_state import MeshStateStore, get_mesh_state_store

if TYPE_CHECKING:
    from openprogram.host._platform.terminal_process import TerminalProcess

_log = logging.getLogger(__name__)

_MAX_ACTIVE_PTYS = 16
_SCROLLBACK_BYTES = 256 * 1024
_MAX_INPUT_BYTES = 64 * 1024


def default_shell_argv() -> list[str]:
    """The shell a session opens when the caller names no command."""
    if sys.platform != "win32":
        return ["/bin/sh"]
    from openprogram.host._platform import command_shell

    return command_shell.host_shell().interactive_argv()


@dataclass
class _PtySubscriber:
    viewer_id: str
    peer_node_id: str | None
    queue: asyncio.Queue[dict[str, Any]]


@dataclass
class _LivePtyProcess:
    pty_id: str
    owner_node_id: str
    created_by_node_id: str
    project_id: str
    command: tuple[str, ...]
    cols: int
    rows: int
    master_fd: int
    #: None for a session in a Windows pseudo console, which is ``terminal``.
    proc: asyncio.subprocess.Process | None
    loop: asyncio.AbstractEventLoop
    scrollback: deque[bytes] = field(default_factory=deque)
    scrollback_size: int = 0
    subscribers: dict[str, _PtySubscriber] = field(default_factory=dict)
    closed: bool = False
    wait_task: asyncio.Task[None] | None = None
    read_tasks: list[asyncio.Task[None]] = field(default_factory=list)
    on_exit: Callable[[], None] | None = None
    #: Holds everything the session started, on Windows.
    tree: ProcessTreeOwner | None = None
    terminal: TerminalProcess | None = None
    store: MeshStateStore | None = None
    write_lock: threading.Lock = field(default_factory=threading.Lock)
    decoders: dict[str, Any] = field(
        default_factory=lambda: {
            "stdout": codecs.getincrementaldecoder("utf-8")(errors="replace"),
            "stderr": codecs.getincrementaldecoder("utf-8")(errors="replace"),
        }
    )
    dlp_tails: dict[str, str] = field(default_factory=lambda: {"stdout": "", "stderr": ""})


def _start_terminal(argv: list[str], env: dict[str, str], **options: Any) -> TerminalProcess:
    """Start ``argv`` in a Windows pseudo console, off the event loop."""
    from openprogram.host._platform.terminal_process import TerminalProcess

    return TerminalProcess(argv, env, **options)


def _follow_terminal(
    terminal: TerminalProcess, loop: asyncio.AbstractEventLoop, take: Callable[[bytes], None],
) -> asyncio.Future[int]:
    """Pass a Windows terminal's output to ``take`` on ``loop``; the result is its exit code, after the last output."""
    ended: asyncio.Future[int] = loop.create_future()
    # At most this many chunks wait for the loop, so that a program that
    # writes faster waits, as at a POSIX terminal.
    room = threading.Semaphore(8)

    def taken(chunk: bytes) -> None:
        room.release()
        take(chunk)

    def end(code: int) -> None:
        if not ended.done():
            ended.set_result(code)

    def follow() -> None:
        try:
            while chunk := terminal.read():
                while not room.acquire(timeout=1):
                    if loop.is_closed():
                        raise RuntimeError("Event loop is closed")
                loop.call_soon_threadsafe(taken, chunk)
            loop.call_soon_threadsafe(end, terminal.wait())
        except RuntimeError:  # the loop has closed
            terminal.kill()
            while terminal.read():
                pass

    threading.Thread(target=follow, name="mesh-pty-output", daemon=True).start()
    return ended


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    if fd < 0 or fcntl is None or termios is None:
        return
    winsize = struct.pack("HHHH", max(5, min(int(rows), 200)), max(20, min(int(cols), 400)), 0, 0)
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)
    except OSError:
        _log.debug("TIOCSWINSZ failed on fd %s", fd, exc_info=True)


def _scrub_terminal_chunk(live: _LivePtyProcess, raw: bytes, *, stream_name: str = "stdout") -> bytes:
    """Apply per-stream incremental UTF-8 decoding and sliding-window DLP redaction safely."""
    with live.write_lock:
        dec = live.decoders.get(stream_name)
        if dec is None:
            dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
            live.decoders[stream_name] = dec
        decoded = dec.decode(raw, final=False)
        if not decoded:
            return b""
        prev_tail = live.dlp_tails.get(stream_name, "")
        window = prev_tail + decoded
        clean_window = _scrub_dlp(window, allow_block=False)
        live.dlp_tails[stream_name] = decoded[-96:]
    if len(clean_window) > len(window) - len(decoded):
        prefix_len = max(0, len(window) - len(decoded))
        emitted = clean_window[prefix_len:]
    else:
        emitted = clean_window
    return emitted.encode("utf-8", errors="replace")


class MeshPtyManager:
    """Manages interactive local PTY processes streamable to N local or paired mesh viewers."""

    def __init__(self, *, store: MeshStateStore | None = None) -> None:
        self._explicit_store = store
        self._lock = threading.Lock()
        self._sessions: dict[str, _LivePtyProcess] = {}

    def active_session_count(self) -> int:
        with self._lock:
            return sum(1 for s in self._sessions.values() if not s.closed)

    def _store(self) -> MeshStateStore:
        return self._explicit_store or get_mesh_state_store()

    def _resolve_project_cwd(self, project_id: str, owner_node_id: str, *, store: MeshStateStore | None = None) -> Path:
        st = store or self._store()
        _proj, root = _resolve_local_project_root(st, project_id)
        return root

    async def spawn_session(
        self,
        *,
        project_id: str,
        command: list[str] | tuple[str, ...] | None = None,
        cols: int = 120,
        rows: int = 32,
        created_by_node_id: str | None = None,
        store: MeshStateStore | None = None,
    ) -> dict[str, Any]:
        if is_pty_draining():
            raise RuntimeError("worker_draining")
        st = store or self._store()
        ident = await asyncio.to_thread(st.get_identity)
        with self._lock:
            active_cnt = sum(1 for s in self._sessions.values() if not s.closed)
            if active_cnt >= _MAX_ACTIVE_PTYS:
                raise RuntimeError(f"maximum active mesh PTY limit ({_MAX_ACTIVE_PTYS}) reached")

        cwd = await asyncio.to_thread(self._resolve_project_cwd, project_id, ident.node_id, store=st)
        cmd = tuple(str(x) for x in (command or ()) if str(x))
        # A sender asks for a plain shell as /bin/sh whatever computer it is
        # for; Windows has no such file.
        if not cmd or (sys.platform == "win32" and cmd == ("/bin/sh",)):
            cmd = tuple(default_shell_argv())
        c_cols = max(20, min(int(cols), 400))
        c_rows = max(5, min(int(rows), 200))
        creator = str(created_by_node_id or ident.node_id).strip() or ident.node_id
        pty_id = f"pty_{uuid.uuid4().hex[:14]}"

        tree: ProcessTreeOwner | None = None
        terminal: TerminalProcess | None = None
        proc: asyncio.subprocess.Process | None = None
        use_pty = pty is not None and fcntl is not None and termios is not None
        master_fd = -1
        slave_fd = -1
        env = _scrubbed_exec_env()
        env["TERM"] = "xterm-256color"
        env["COLUMNS"] = str(c_cols)
        env["LINES"] = str(c_rows)

        if use_pty:
            master_fd, slave_fd = pty.openpty()
            _set_winsize(slave_fd, c_cols, c_rows)
            os.set_blocking(master_fd, False)
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    cwd=str(cwd),
                    env=env,
                    start_new_session=True,
                )
            except Exception:
                os.close(slave_fd)
                os.close(master_fd)
                raise
            os.close(slave_fd)
        elif sys.platform == "win32" and interactive_pty_available():
            tree = ProcessTreeOwner()
            terminal = await asyncio.to_thread(
                _start_terminal, _windows_program(list(cmd), cwd), env, cwd=str(cwd), cols=c_cols, rows=c_rows, tree=tree)
        else:
            spawn_kwargs: dict[str, Any] = {
                "stdin": asyncio.subprocess.PIPE,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
                "cwd": str(cwd),
                "env": env,
            }
            if sys.platform == "win32":
                tree = ProcessTreeOwner()
                proc = await tree.create_subprocess_exec(
                    *cmd, creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0), **spawn_kwargs)
            else:
                proc = await asyncio.create_subprocess_exec(*cmd, start_new_session=True, **spawn_kwargs)

        loop = asyncio.get_running_loop()
        live = _LivePtyProcess(
            pty_id=pty_id,
            owner_node_id=ident.node_id,
            created_by_node_id=creator,
            project_id=project_id,
            command=cmd,
            cols=c_cols,
            rows=c_rows,
            master_fd=master_fd,
            proc=proc,
            loop=loop,
            store=st,
            tree=tree,
            terminal=terminal,
        )

        def _broadcast(frame: dict[str, Any]) -> None:
            with self._lock:
                subs = list(live.subscribers.values())
            for sub in subs:
                try:
                    sub.queue.put_nowait(frame)
                except asyncio.QueueFull:
                    pass

        def _emit_chunk(chunk: bytes, *, stream_name: str = "stdout") -> None:
            clean = _scrub_terminal_chunk(live, chunk, stream_name=stream_name)
            if not clean:
                return
            with self._lock:
                live.scrollback.append(clean)
                live.scrollback_size += len(clean)
                while live.scrollback_size > _SCROLLBACK_BYTES and live.scrollback:
                    popped = live.scrollback.popleft()
                    live.scrollback_size -= len(popped)
            _broadcast({"type": "pty.output", "pty_id": pty_id, "data_utf8": clean.decode("utf-8", errors="replace")})

        def _on_readable() -> None:
            if live.closed or master_fd < 0:
                return
            try:
                chunk = os.read(master_fd, 8192)
            except BlockingIOError:
                return
            except OSError:
                chunk = b""
            if not chunk:
                try:
                    loop.remove_reader(master_fd)
                except Exception:
                    _log.debug("remove_reader on EOF failed for %s", pty_id, exc_info=True)
                return
            _emit_chunk(chunk, stream_name="stdout")

        async def _pump_pipe(stream: asyncio.StreamReader | None, stream_name: str) -> None:
            if stream is None:
                return
            try:
                while not live.closed:
                    chunk = await stream.read(8192)
                    if not chunk:
                        break
                    _emit_chunk(chunk, stream_name=stream_name)
            except asyncio.CancelledError:
                return
            except Exception:
                _log.debug("pipe reader failed for %s", pty_id, exc_info=True)

        ended = None if terminal is None else _follow_terminal(terminal, loop, _emit_chunk)

        async def _watch_exit() -> None:
            try:
                rc = await (proc.wait() if ended is None else ended)
            except asyncio.CancelledError:
                return
            _broadcast({"type": "pty.exit", "pty_id": pty_id, "exit_code": int(rc)})
            await self.close_session(pty_id, status="exited", store=st)

        if master_fd >= 0:
            loop.add_reader(master_fd, _on_readable)
        elif proc is not None:
            for stream, tag in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
                if stream is not None:
                    live.read_tasks.append(
                        asyncio.create_task(_pump_pipe(stream, tag), name=f"mesh-pty-{tag}-{pty_id}")
                    )
        live.wait_task = asyncio.create_task(_watch_exit(), name=f"mesh-pty-wait-{pty_id}")

        with self._lock:
            self._sessions[pty_id] = live

        return await asyncio.to_thread(
            st.create_pty_session,
            pty_id,
            owner_node_id=ident.node_id,
            project_id=project_id,
            command=list(cmd),
            cols=c_cols,
            rows=c_rows,
            created_by_node_id=creator,
        )

    def attach(self, pty_id: str, *, viewer_id: str | None = None, peer_node_id: str | None = None) -> tuple[str, bytes, asyncio.Queue[dict[str, Any]]]:
        with self._lock:
            live = self._sessions.get(pty_id)
            if live is None or live.closed:
                raise KeyError(f"unknown or closed pty_id: {pty_id}")
            vid = viewer_id or f"v_{uuid.uuid4().hex[:10]}"
            q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
            live.subscribers[vid] = _PtySubscriber(viewer_id=vid, peer_node_id=peer_node_id, queue=q)
            replay = b"".join(live.scrollback)
            return vid, replay, q

    def detach(self, pty_id: str, viewer_id: str) -> None:
        with self._lock:
            live = self._sessions.get(pty_id)
            if live is not None:
                live.subscribers.pop(viewer_id, None)

    def write_input(self, pty_id: str, data: bytes) -> None:
        if len(data) > _MAX_INPUT_BYTES:
            raise ValueError(f"PTY input exceeds max chunk size {_MAX_INPUT_BYTES}")
        with self._lock:
            live = self._sessions.get(pty_id)
            if live is None or live.closed:
                raise KeyError(f"unknown or closed pty_id: {pty_id}")
        with live.write_lock:
            if live.closed:
                raise KeyError(f"unknown or closed pty_id: {pty_id}")
            fd = live.master_fd
            if live.terminal is not None:
                if live.terminal.waiting > 512 * 1024:
                    raise RuntimeError("PTY input buffer full; try smaller write")
                live.terminal.write(data)
                return
            if fd < 0:
                stdin = live.proc.stdin
                if stdin is None or stdin.is_closing():
                    raise RuntimeError("PTY input stream is closed")
                transport = getattr(stdin, "transport", None)
                if transport is not None and hasattr(transport, "get_write_buffer_size"):
                    if int(transport.get_write_buffer_size() or 0) > (512 * 1024):
                        raise RuntimeError("PTY input buffer full; try smaller write")
                payload = bytes(data)

                def _write_pipe() -> None:
                    if not live.closed and not stdin.is_closing():
                        stdin.write(payload)

                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    running_loop = None
                if running_loop is live.loop:
                    _write_pipe()
                else:
                    if live.loop.is_closed():
                        raise RuntimeError("PTY event loop is closed")
                    try:
                        live.loop.call_soon_threadsafe(_write_pipe)
                    except RuntimeError as exc:
                        raise RuntimeError("PTY event loop is closed") from exc
                return
            view = memoryview(data)
            written = 0
            retries = 0
            while written < len(view):
                try:
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        break
                    written += n
                except BlockingIOError:
                    retries += 1
                    if retries >= 16:
                        raise RuntimeError("PTY input buffer full; try smaller write") from None

    def resize(self, pty_id: str, cols: int, rows: int) -> tuple[int, int]:
        c = max(20, min(int(cols), 400))
        r = max(5, min(int(rows), 200))
        with self._lock:
            live = self._sessions.get(pty_id)
            if live is None or live.closed:
                raise KeyError(f"unknown or closed pty_id: {pty_id}")
            live.cols = c
            live.rows = r
            fd = live.master_fd
            subs = list(live.subscribers.values())
        _set_winsize(fd, c, r)
        if live.terminal is not None:
            live.terminal.resize(c, r)
        for sub in subs:
            try:
                sub.queue.put_nowait({"type": "pty.resized", "pty_id": pty_id, "cols": c, "rows": r})
            except asyncio.QueueFull:
                pass
        return c, r

    async def close_session(
        self,
        pty_id: str,
        *,
        status: str = "closed",
        store: MeshStateStore | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            live = self._sessions.get(pty_id)
        eff_store = store or (live.store if live is not None and live.store is not None else self._store())
        if live is not None:
            cur_task = asyncio.current_task()
            should_cleanup = False
            with live.write_lock:
                if not live.closed:
                    live.closed = True
                    should_cleanup = True
            if should_cleanup:
                if live.master_fd >= 0:
                    try:
                        live.loop.remove_reader(live.master_fd)
                    except Exception:
                        _log.debug("remove_reader skipped on %s", pty_id, exc_info=True)
                if live.tree is not None and (live.terminal is None or status != "exited"):
                    # Programs left running by a shell that ended by itself go on.
                    if status == "exited":
                        live.tree.release()
                    else:
                        live.tree.terminate()
                if live.terminal is not None:
                    # After the shell's own end it closes with what the shell left running.
                    if status != "exited":
                        await asyncio.to_thread(live.terminal.close)
                elif live.proc.returncode is None:
                    try:
                        if sys.platform != "win32" and hasattr(os, "killpg") and hasattr(os, "getpgid"):
                            os.killpg(os.getpgid(live.proc.pid), signal.SIGKILL)
                        else:
                            live.proc.kill()
                    except Exception:
                        try:
                            live.proc.kill()
                        except Exception:
                            _log.debug("killpg fallback failed for %s", pty_id, exc_info=True)
                    try:
                        await asyncio.wait_for(live.proc.wait(), timeout=1.0)
                    except Exception:
                        _log.debug("proc wait timed out for %s", pty_id, exc_info=True)
                for task in live.read_tasks:
                    if not task.done() and task is not cur_task:
                        task.cancel()
                if live.wait_task is not None and not live.wait_task.done() and live.wait_task is not cur_task:
                    live.wait_task.cancel()
                with live.write_lock:
                    if live.master_fd >= 0:
                        try:
                            os.close(live.master_fd)
                        except OSError:
                            _log.debug("master_fd already closed for %s", pty_id, exc_info=True)
                    elif live.proc is not None and live.proc.stdin is not None and not live.proc.stdin.is_closing():
                        try:
                            live.proc.stdin.close()
                        except Exception:
                            _log.debug("pipe stdin close failed for %s", pty_id, exc_info=True)
                with self._lock:
                    subs = list(live.subscribers.values())
                    live.subscribers.clear()
                    self._sessions.pop(pty_id, None)
                for sub in subs:
                    try:
                        sub.queue.put_nowait({"type": "pty.closed", "pty_id": pty_id, "reason": status})
                    except asyncio.QueueFull:
                        pass
        try:
            return await asyncio.to_thread(eff_store.close_pty_session, pty_id, status=status)
        except Exception:
            _log.debug("close_pty_session skipped for %s", pty_id, exc_info=True)
            return None

    async def close_all(self) -> None:
        with self._lock:
            ids = list(self._sessions.keys())
        for pid in ids:
            await self.close_session(pid)

    async def revoke_peer(self, node_id: str) -> int:
        """Immediately disconnect all viewers from *node_id* and terminate peer-created PTYs."""
        nid = str(node_id or "").strip()
        if not nid:
            return 0
        to_close: list[str] = []
        with self._lock:
            for pid, live in self._sessions.items():
                if live.created_by_node_id == nid:
                    to_close.append(pid)
                else:
                    drop_vids = [vid for vid, s in live.subscribers.items() if s.peer_node_id == nid]
                    for vid in drop_vids:
                        sub = live.subscribers.pop(vid, None)
                        if sub is not None:
                            try:
                                sub.queue.put_nowait({"type": "pty.revoked", "pty_id": pid})
                            except asyncio.QueueFull:
                                pass
        for pid in to_close:
            await self.close_session(pid, status="revoked")
        return len(to_close)


_PTY_LOCK = threading.Lock()
_DEFAULT_PTY_MGR: MeshPtyManager | None = None
_PTY_DRAINING = threading.Event()


def set_pty_draining(draining: bool) -> None:
    if draining:
        _PTY_DRAINING.set()
    else:
        _PTY_DRAINING.clear()


def is_pty_draining() -> bool:
    return _PTY_DRAINING.is_set()


def get_mesh_pty_manager() -> MeshPtyManager:
    global _DEFAULT_PTY_MGR
    with _PTY_LOCK:
        if _DEFAULT_PTY_MGR is None:
            _DEFAULT_PTY_MGR = MeshPtyManager()
        return _DEFAULT_PTY_MGR


def reset_mesh_pty_manager() -> None:
    global _DEFAULT_PTY_MGR
    with _PTY_LOCK:
        _DEFAULT_PTY_MGR = None


def active_pty_session_count() -> int:
    with _PTY_LOCK:
        mgr = _DEFAULT_PTY_MGR
    return mgr.active_session_count() if mgr is not None else 0


__all__ = [
    "MeshPtyManager",
    "active_pty_session_count",
    "get_mesh_pty_manager",
    "is_pty_draining",
    "reset_mesh_pty_manager",
    "set_pty_draining",
]
