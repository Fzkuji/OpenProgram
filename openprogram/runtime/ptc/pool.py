"""Persistent warm Python sandbox pool for low-latency Programmatic Tool Calling."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextlib
from dataclasses import dataclass, field
import json
import logging
import os
import subprocess
import sys
import time
from typing import Any, Awaitable, Callable
import uuid
import weakref

from openprogram.runtime.ptc.broker import PTCToolBroker
from openprogram.runtime.ptc.protocol import (
    MAX_FRAME_BYTES,
    MAX_OUTPUT_BYTES,
    read_frame_fd,
    write_frame_fd,
)

_log = logging.getLogger(__name__)

_WARM_CHILD_BOOTSTRAP = r"""
import ast
import asyncio
import contextlib
import gc
import io
import json
import os
import struct
import sys
import threading

_HEADER = struct.Struct("!I")
_STDIO = os.environ.pop("OPENPROGRAM_PTC_STDIO", "") == "1"
_REQ_FD = -1 if _STDIO else int(os.environ.pop("OPENPROGRAM_PTC_REQ_FD"))
_RESP_FD = -1 if _STDIO else int(os.environ.pop("OPENPROGRAM_PTC_RESP_FD"))
_MEM_MB = int(os.environ.pop("OPENPROGRAM_PTC_MEM_MB", "0") or "0")
_MAX_FRAME = int(os.environ.pop("OPENPROGRAM_PTC_MAX_FRAME", str(2 * 1024 * 1024)))
_MAX_OUT = int(os.environ.pop("OPENPROGRAM_PTC_MAX_OUTPUT", str(65536)))
_STDIO_PREFIX = "__OP_PTC_FRAME__:"
_REAL_OUT = sys.__stdout__
_STDIO_WRITE_LOCK = threading.Lock()

try:
    import resource
    if _MEM_MB > 0 and sys.platform.startswith("linux"):
        lim = _MEM_MB * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (lim, lim))
except Exception:
    pass


def _read_exact(fd: int, n: int) -> bytes:
    parts = []
    left = n
    while left > 0:
        chunk = os.read(fd, left)
        if not chunk:
            break
        parts.append(chunk)
        left -= len(chunk)
    return b"".join(parts)


def _read_frame(fd: int):
    hdr = _read_exact(fd, _HEADER.size)
    if not hdr:
        return None
    (length,) = _HEADER.unpack(hdr)
    if length > _MAX_FRAME:
        raise ValueError(f"frame {length} exceeds max {_MAX_FRAME}")
    body = _read_exact(fd, length)
    if len(body) < length:
        raise EOFError("truncated frame")
    return json.loads(body.decode("utf-8"))


def _write_frame(fd: int, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    if len(body) > _MAX_FRAME:
        raise ValueError(f"PTC frame too large: {len(body)} bytes > {_MAX_FRAME}")
    wire = _HEADER.pack(len(body)) + body
    view = memoryview(wire)
    sent = 0
    while sent < len(wire):
        w = os.write(fd, view[sent:])
        if w <= 0:
            raise OSError("short write")
        sent += w


def _read_msg(fd: int):
    if _STDIO:
        line = sys.stdin.readline()
        if not line:
            return None
        raw = line.strip()
        while not raw:
            line = sys.stdin.readline()
            if not line:
                return None
            raw = line.strip()
        return json.loads(raw)
    return _read_frame(fd)


def _write_msg(fd: int, payload: dict) -> None:
    if _STDIO:
        wire_obj = payload
        body = json.dumps(wire_obj, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(body.encode("utf-8")) > _MAX_FRAME:
            trimmed = dict(wire_obj)
            trimmed["stdout"] = ""
            trimmed["stderr"] = ""
            body = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"), default=str)
            if len(body.encode("utf-8")) > _MAX_FRAME:
                body = json.dumps(
                    {
                        "op": str(payload.get("op") or "done"),
                        "run_id": payload.get("run_id"),
                        "ok": False,
                        "error": f"PTCReturnTooLarge: payload exceeds frame limit ({_MAX_FRAME} bytes)",
                        "stdout": "",
                        "stderr": _clip(str(payload.get("stderr") or ""))[:1024],
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                    default=str,
                )
        line = _STDIO_PREFIX + body + "\n"
        with _STDIO_WRITE_LOCK:
            _REAL_OUT.write(line)
            _REAL_OUT.flush()
        return
    try:
        _write_frame(fd, payload)
    except ValueError:
        _write_frame(
            fd,
            {
                "op": str(payload.get("op") or "done"),
                "run_id": payload.get("run_id"),
                "ok": False,
                "error": f"PTCReturnTooLarge: payload exceeds frame limit ({_MAX_FRAME} bytes)",
                "stdout": "",
                "stderr": _clip(str(payload.get("stderr") or ""))[:1024],
            },
        )


def _clip(text: str) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= _MAX_OUT:
        return text
    return raw[:_MAX_OUT].decode("utf-8", errors="replace") + "\n...(truncated)"


class _WarmToolsProxy:
    def __init__(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        self._next_id = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._write_lock = asyncio.Lock()
        self._run_queue: asyncio.Queue = asyncio.Queue()
        self._current_run_id = ""
        self._result = None
        self._has_explicit_result = False

    def reset(self, run_id: str) -> None:
        self._current_run_id = run_id
        self._result = None
        self._has_explicit_result = False

    def set_result(self, value) -> None:
        self._result = value
        self._has_explicit_result = True

    async def _rpc(self, op: str, **params):
        req_id = self._next_id
        self._next_id += 1
        fut = self._loop.create_future()
        self._pending[req_id] = fut
        async with self._write_lock:
            await asyncio.to_thread(
                _write_msg,
                _REQ_FD,
                {"id": req_id, "run_id": self._current_run_id, "op": op, **params},
            )
        return await fut

    async def call(self, name: str, **arguments):
        frame = await self._rpc("call_tool", name=name, arguments=arguments)
        if "error" in frame and "result" not in frame:
            return {"ok": False, "error": "RPC_ERROR", "message": str(frame["error"])}
        return frame.get("result") if "result" in frame else frame

    async def batch(self, calls):
        items = [{"name": n, "arguments": dict(a or {})} for n, a in calls]
        frame = await self._rpc("call_batch", calls=items)
        if "error" in frame and "results" not in frame:
            return [{"ok": False, "error": "RPC_ERROR", "message": str(frame["error"])}]
        return frame.get("results") if "results" in frame else frame

    def _pump_inputs(self) -> None:
        err: BaseException = EOFError("broker disconnected")
        try:
            while True:
                frame = _read_msg(_RESP_FD)
                if frame is None:
                    self._loop.call_soon_threadsafe(self._run_queue.put_nowait, None)
                    return
                if frame.get("op") == "run":
                    self._loop.call_soon_threadsafe(self._run_queue.put_nowait, frame)
                    continue
                if frame.get("op") == "shutdown":
                    self._loop.call_soon_threadsafe(self._run_queue.put_nowait, None)
                    return
                req_id = frame.get("id")
                fut = self._pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    self._loop.call_soon_threadsafe(fut.set_result, frame)
        except Exception as exc:
            err = exc
            self._loop.call_soon_threadsafe(self._run_queue.put_nowait, None)
        finally:
            for req_id in list(self._pending.keys()):
                fut = self._pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    self._loop.call_soon_threadsafe(fut.set_exception, err)


def _compile_entry(source: str):
    tree = ast.parse(source, filename="<ptc>", mode="exec")
    fn = ast.AsyncFunctionDef(
        name="__ptc_main__",
        args=ast.arguments(
            posonlyargs=[],
            args=[ast.arg(arg="tools")],
            vararg=None,
            kwonlyargs=[],
            kw_defaults=[],
            kwarg=None,
            defaults=[],
        ),
        body=tree.body or [ast.Pass()],
        decorator_list=[],
        returns=None,
        type_params=[],
    )
    mod = ast.Module(body=[fn], type_ignores=[])
    ast.fix_missing_locations(mod)
    ns = {}
    exec(compile(mod, "<ptc>", "exec"), ns, ns)
    return ns["__ptc_main__"], ns


async def _main():
    loop = asyncio.get_running_loop()
    proxy = _WarmToolsProxy(loop)
    reader_thread = threading.Thread(target=proxy._pump_inputs, daemon=True)
    reader_thread.start()
    try:
        while True:
            cmd = await proxy._run_queue.get()
            if cmd is None:
                return
            run_id = str(cmd.get("run_id") or "")
            code = str(cmd.get("code") or "")
            proxy.reset(run_id)
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            ns = None
            try:
                fn, ns = _compile_entry(code)
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    ret = await fn(proxy)
                final_val = proxy._result if proxy._has_explicit_result else ret
                try:
                    json.dumps(final_val)
                except TypeError:
                    final_val = str(final_val)
                payload = {
                    "op": "done",
                    "run_id": run_id,
                    "ok": True,
                    "return_value": final_val,
                    "stdout": _clip(out_buf.getvalue()),
                    "stderr": _clip(err_buf.getvalue()),
                }
            except BaseException as exc:
                payload = {
                    "op": "done",
                    "run_id": run_id,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "stdout": _clip(out_buf.getvalue()),
                    "stderr": _clip(err_buf.getvalue()),
                }
            finally:
                if isinstance(ns, dict):
                    ns.clear()
                gc.collect()
            async with proxy._write_lock:
                await asyncio.to_thread(_write_msg, _REQ_FD, payload)
    finally:
        if not _STDIO and _REQ_FD >= 0:
            try:
                os.close(_REQ_FD)
            except OSError:
                pass


asyncio.run(_main())
"""


WarmKey = tuple[str, str, str, str, int]
RpcDispatcher = Callable[[dict[str, Any], Callable[[dict[str, Any]], Awaitable[None]]], Awaitable[None]]


@dataclass
class _WarmWorker:
    key: WarmKey
    proc: asyncio.subprocess.Process
    req_r: int
    req_w: int
    resp_r: int
    resp_w: int
    active_isolation: str
    created_at: float
    last_used_at: float
    stdio_mode: bool = False
    container_name: str | None = None
    runs_count: int = 0
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    exec_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pump_task: asyncio.Task[Any] | None = None
    pump_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    active_run_id: str | None = None
    active_done_fut: asyncio.Future[dict[str, Any]] | None = None
    active_dispatcher: RpcDispatcher | None = None
    in_use: bool = False
    closed: bool = False


def _check_worker_rss_mb(pid: int | None) -> float | None:
    """Return resident set size in MiB on non-Linux hosts where RLIMIT_AS is unavailable."""
    if not pid or pid <= 0 or sys.platform.startswith("linux") or os.name == "nt":
        return None
    try:
        out = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(int(pid))],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
        raw = (out.stdout or "").strip()
        if raw and raw.isdigit():
            return float(int(raw)) / 1024.0
    except Exception:
        _log.debug("warm worker RSS probe skipped for pid=%s", pid, exc_info=True)
    return None


class WarmSandboxPool:
    """Bounded LRU pool of persistent isolated Python workers keyed by ``(workspace_id, session_id)``."""

    def __init__(
        self,
        *,
        max_workers: int = 8,
        idle_ttl_s: float = 180.0,
        max_runs_per_worker: int = 64,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_workers = max(1, int(max_workers))
        self.idle_ttl_s = max(5.0, float(idle_ttl_s))
        self.max_runs_per_worker = max(1, int(max_runs_per_worker))
        self._clock = clock
        self._lock = asyncio.Lock()
        self._workers: "OrderedDict[WarmKey, _WarmWorker]" = OrderedDict()
        self._hits = 0
        self._misses = 0
        self._recycles = 0

    async def _send_reply(self, worker: _WarmWorker, payload: dict[str, Any]) -> None:
        if worker.closed:
            return
        async with worker.write_lock:
            with contextlib.suppress(OSError, Exception):
                if worker.stdio_mode and worker.proc.stdin is not None:
                    wire = (
                        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
                    ).encode("utf-8")
                    worker.proc.stdin.write(wire)
                    await worker.proc.stdin.drain()
                elif worker.resp_w >= 0:
                    await asyncio.to_thread(write_frame_fd, worker.resp_w, payload)

    async def _pump_worker(self, worker: _WarmWorker) -> None:
        try:
            while not worker.closed:
                if worker.stdio_mode:
                    if worker.proc.stdout is None:
                        return
                    raw_line = await worker.proc.stdout.readline()
                    if not raw_line:
                        return
                    line_s = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line_s.startswith("__OP_PTC_FRAME__:"):
                        continue
                    try:
                        frame = json.loads(line_s[len("__OP_PTC_FRAME__:"):])
                    except ValueError:
                        continue
                else:
                    frame = await asyncio.to_thread(read_frame_fd, worker.req_r)
                    if frame is None:
                        return
                op = frame.get("op")
                if op == "done":
                    fut = worker.active_done_fut
                    if (
                        fut is not None
                        and not fut.done()
                        and frame.get("run_id") == worker.active_run_id
                    ):
                        fut.set_result(frame)
                    continue
                disp = worker.active_dispatcher
                if disp is not None:
                    t = asyncio.create_task(disp(frame, lambda reply: self._send_reply(worker, reply)))
                    worker.pump_tasks.add(t)
                    t.add_done_callback(worker.pump_tasks.discard)
        except asyncio.CancelledError:
            # The frame read runs in a thread that cancellation cannot stop; it only
            # returns once the child's end of the pipe closes. Without a pump the worker
            # can never be served again, so end it rather than leave the thread blocked
            # (which also blocks the event loop's executor shutdown).
            if worker.proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    worker.proc.kill()
            raise
        except Exception as exc:
            fut = worker.active_done_fut
            if fut is not None and not fut.done():
                fut.set_exception(EOFError(f"warm PTC IPC failed: {exc}"))
        finally:
            fut = worker.active_done_fut
            if fut is not None and not fut.done():
                fut.set_exception(EOFError("warm PTC worker exited"))

    async def _destroy_worker(self, worker: _WarmWorker) -> None:
        if worker.closed:
            return
        worker.closed = True
        from openprogram.runtime.ptc.runner import _cleanup_docker_container

        try:
            if worker.pump_task is not None and not worker.pump_task.done():
                worker.pump_task.cancel()
            for t in list(worker.pump_tasks):
                t.cancel()
            if worker.stdio_mode and worker.proc.stdin is not None:
                with contextlib.suppress(Exception):
                    worker.proc.stdin.close()
            if worker.proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, Exception):
                    worker.proc.kill()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(worker.proc.wait(), timeout=1.0)
            if worker.pump_task is not None:
                await asyncio.gather(worker.pump_task, return_exceptions=True)
            if worker.pump_tasks:
                await asyncio.gather(*worker.pump_tasks, return_exceptions=True)
        finally:
            for fd in (worker.req_r, worker.req_w, worker.resp_r, worker.resp_w):
                if fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(fd)
            if worker.container_name:
                await asyncio.shield(_cleanup_docker_container(worker.container_name))

    def _pop_expired_locked(self, now: float) -> list[_WarmWorker]:
        stale: list[_WarmWorker] = []
        for k, w in list(self._workers.items()):
            dead = (w.proc.returncode is not None) or w.closed
            idle_expired = (not w.in_use) and (not w.exec_lock.locked()) and ((now - w.last_used_at) >= self.idle_ttl_s)
            if dead or idle_expired:
                stale.append(self._workers.pop(k))
        return stale

    async def _spawn_worker(
        self,
        key: WarmKey,
        *,
        cwd: str | None,
        eff_mode: str,
        require_isolation: bool,
        memory_limit_mb: int,
    ) -> _WarmWorker:
        from openprogram.runtime.ptc.runner import _build_ptc_command, _child_env

        env_extra = {
            "OPENPROGRAM_PTC_STDIO": "1",
            "OPENPROGRAM_PTC_MAX_FRAME": str(MAX_FRAME_BYTES),
            "OPENPROGRAM_PTC_MAX_OUTPUT": str(MAX_OUTPUT_BYTES),
        }
        cname = f"op_ptcw_{uuid.uuid4().hex[:12]}" if str(eff_mode).strip().lower() == "container" else None
        cmd, active_isolation = _build_ptc_command(
            cwd,
            isolation_mode=eff_mode,
            require_isolation=require_isolation,
            bootstrap=_WARM_CHILD_BOOTSTRAP,
            memory_limit_mb=memory_limit_mb,
            env_vars=env_extra if str(eff_mode).strip().lower() == "container" else None,
            container_name=cname,
        )
        if active_isolation == "container" or sys.platform == "win32":
            is_container = active_isolation == "container"
            spawn_env = None
            if not is_container:
                cname = None
                spawn_env = _child_env(-1, -1, memory_limit_mb=memory_limit_mb, timeout_s=self.idle_ttl_s)
                spawn_env.update(env_extra)
                spawn_env.pop("OPENPROGRAM_PTC_CPU_S", None)
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                cwd=cwd or None,
                env=spawn_env,
                limit=MAX_FRAME_BYTES + 4096,
            )
            now = self._clock()
            worker = _WarmWorker(
                key=key,
                proc=proc,
                req_r=-1,
                req_w=-1,
                resp_r=-1,
                resp_w=-1,
                active_isolation=active_isolation,
                created_at=now,
                last_used_at=now,
                stdio_mode=True,
                container_name=cname,
            )
            worker.pump_task = asyncio.create_task(self._pump_worker(worker), name="ptc-warm-pump")
            return worker

        req_r, req_w = os.pipe()
        resp_r, resp_w = os.pipe()
        env = _child_env(req_w, resp_r, memory_limit_mb=memory_limit_mb, timeout_s=self.idle_ttl_s)
        env["OPENPROGRAM_PTC_MAX_FRAME"] = str(MAX_FRAME_BYTES)
        env["OPENPROGRAM_PTC_MAX_OUTPUT"] = str(MAX_OUTPUT_BYTES)
        env.pop("OPENPROGRAM_PTC_CPU_S", None)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                cwd=cwd or None,
                env=env,
                pass_fds=(req_w, resp_r),
            )
        except Exception:
            for fd in (req_r, req_w, resp_r, resp_w):
                with contextlib.suppress(OSError):
                    os.close(fd)
            raise

        # Close child-side pipe ends in parent immediately.
        for fd in (req_w, resp_r):
            with contextlib.suppress(OSError):
                os.close(fd)

        now = self._clock()
        worker = _WarmWorker(
            key=key,
            proc=proc,
            req_r=req_r,
            req_w=-1,
            resp_r=-1,
            resp_w=resp_w,
            active_isolation=active_isolation,
            created_at=now,
            last_used_at=now,
            stdio_mode=False,
        )
        worker.pump_task = asyncio.create_task(self._pump_worker(worker), name="ptc-warm-pump")
        return worker

    async def execute(
        self,
        code: str,
        *,
        broker: PTCToolBroker,
        dispatcher: RpcDispatcher,
        workspace_id: str,
        session_id: str,
        cwd: str | None,
        timeout_s: float,
        memory_limit_mb: int,
        eff_mode: str,
        require_isolation: bool,
        snapshot_on_failure: bool = False,
    ) -> dict[str, Any] | None:
        """Execute ``code`` in a pooled warm worker, or return ``None`` if cold fallback should run."""
        started = time.monotonic()
        real_cwd = await asyncio.to_thread(os.path.realpath, cwd) if cwd else ""
        key: WarmKey = (
            str(workspace_id or "default"),
            str(session_id or "default"),
            real_cwd,
            str(eff_mode or "os_sandbox"),
            max(0, int(memory_limit_mb)),
        )

        to_destroy: list[_WarmWorker] = []
        worker: _WarmWorker | None = None
        busy_conflict = False
        async with self._lock:
            now = self._clock()
            to_destroy.extend(self._pop_expired_locked(now))
            existing = self._workers.get(key)
            if existing is not None:
                if existing.in_use or existing.exec_lock.locked():
                    # Concurrent call for the same session falls back to cold isolation cleanly.
                    busy_conflict = True
                else:
                    self._workers.move_to_end(key)
                    existing.last_used_at = now
                    existing.in_use = True
                    worker = existing
                    self._hits += 1
            else:
                self._misses += 1

        try:
            if to_destroy:
                await asyncio.shield(
                    asyncio.gather(*(self._destroy_worker(old) for old in to_destroy), return_exceptions=True)
                )
            if busy_conflict:
                return None

            if worker is None:
                worker = await self._spawn_worker(
                    key,
                    cwd=cwd,
                    eff_mode=eff_mode,
                    require_isolation=require_isolation,
                    memory_limit_mb=memory_limit_mb,
                )
                worker.in_use = True
                evicted: list[_WarmWorker] = []
                concurrent_conflict = False
                async with self._lock:
                    if key in self._workers:
                        # Another caller raced and populated the key; discard redundant worker and use cold fallback.
                        evicted.append(worker)
                        concurrent_conflict = True
                    else:
                        self._workers[key] = worker
                        if len(self._workers) > self.max_workers:
                            for ek, ew in list(self._workers.items()):
                                if len(self._workers) <= self.max_workers:
                                    break
                                if ek != key and not ew.in_use and not ew.exec_lock.locked():
                                    self._workers.pop(ek, None)
                                    evicted.append(ew)
                try:
                    if evicted:
                        await asyncio.shield(
                            asyncio.gather(*(self._destroy_worker(ew) for ew in evicted), return_exceptions=True)
                        )
                finally:
                    if concurrent_conflict:
                        worker.in_use = False
                if concurrent_conflict:
                    worker = None
                    return None

            async with worker.exec_lock:
                if worker.closed or worker.proc.returncode is not None:
                    async with self._lock:
                        if self._workers.get(key) is worker:
                            self._workers.pop(key, None)
                    await self._destroy_worker(worker)
                    return None

                run_id = uuid.uuid4().hex[:12]
                loop = asyncio.get_running_loop()
                done_fut: asyncio.Future[dict[str, Any]] = loop.create_future()
                worker.active_run_id = run_id
                worker.active_done_fut = done_fut
                worker.active_dispatcher = dispatcher

                dispatched = False
                timed_out = False
                recycle = False
                result_frame: dict[str, Any] = {}
                ipc_error: str | None = None
                snap_dir: str | None = None
                if snapshot_on_failure and cwd:
                    def _take_snap() -> str | None:
                        import shutil
                        import tempfile
                        from openprogram.host.backend.sandbox_snapshots import LocalCowSandboxDriver

                        if not os.path.isdir(cwd):
                            return None
                        snap_parent = tempfile.mkdtemp(prefix="op_ptc_snap_")
                        snap_candidate = os.path.join(snap_parent, "tree")
                        try:
                            LocalCowSandboxDriver().snapshot(cwd, snap_candidate)
                            return snap_parent
                        except Exception:
                            shutil.rmtree(snap_parent, ignore_errors=True)
                            return None

                    with contextlib.suppress(Exception):
                        snap_dir = await asyncio.to_thread(_take_snap)
                try:
                    run_cmd = {"op": "run", "run_id": run_id, "code": code}
                    async with worker.write_lock:
                        if worker.stdio_mode and worker.proc.stdin is not None:
                            wire = (json.dumps(run_cmd, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                            worker.proc.stdin.write(wire)
                            await worker.proc.stdin.drain()
                        else:
                            await asyncio.to_thread(
                                write_frame_fd,
                                worker.resp_w,
                                run_cmd,
                            )
                    dispatched = True
                    result_frame = await asyncio.wait_for(done_fut, timeout=max(0.1, float(timeout_s)))
                    worker.runs_count += 1
                    worker.last_used_at = self._clock()
                    if worker.runs_count >= self.max_runs_per_worker:
                        recycle = True
                    elif memory_limit_mb > 0 and not sys.platform.startswith("linux"):
                        rss_mb = await asyncio.to_thread(_check_worker_rss_mb, worker.proc.pid)
                        if rss_mb is not None and rss_mb > float(memory_limit_mb):
                            _log.debug(
                                "recycling warm PTC worker pid=%s due to RSS %.1f MiB > %d MiB",
                                worker.proc.pid,
                                rss_mb,
                                memory_limit_mb,
                            )
                            recycle = True
                except asyncio.TimeoutError:
                    timed_out = True
                    recycle = True
                except asyncio.CancelledError:
                    recycle = True
                    async with self._lock:
                        if self._workers.get(key) is worker:
                            self._workers.pop(key, None)
                    await self._destroy_worker(worker)
                    raise
                except Exception as exc:
                    recycle = True
                    if not dispatched:
                        async with self._lock:
                            if self._workers.get(key) is worker:
                                self._workers.pop(key, None)
                        await self._destroy_worker(worker)
                        return None
                    ipc_error = f"PTC IPC error ({type(exc).__name__}): {exc}"
                finally:
                    worker.active_run_id = None
                    worker.active_done_fut = None
                    worker.active_dispatcher = None

                try:
                    should_rollback = bool(
                        snap_dir
                        and cwd
                        and (timed_out or ipc_error or not bool(result_frame.get("ok")))
                    )
                    if should_rollback:
                        recycle = True
                    if recycle:
                        async with self._lock:
                            if self._workers.get(key) is worker:
                                self._workers.pop(key, None)
                                self._recycles += 1
                        await self._destroy_worker(worker)

                    elapsed_ms = (time.monotonic() - started) * 1000
                    if should_rollback and snap_dir is not None:
                        from openprogram.host.backend.sandbox_snapshots import LocalCowSandboxDriver

                        snap_tree = os.path.join(snap_dir, "tree")
                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(LocalCowSandboxDriver().restore, snap_tree, cwd)
                finally:
                    if snap_dir is not None:
                        import shutil

                        def _rm_snap(target: str = snap_dir) -> None:
                            shutil.rmtree(target, ignore_errors=True)

                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(_rm_snap)
                if timed_out:
                    return {
                        "ok": False,
                        "stdout": "",
                        "stderr": "",
                        "return_value": None,
                        "tool_calls_count": broker.ops_used,
                        "elapsed_ms": elapsed_ms,
                        "error": f"PTC execution timed out after {timeout_s}s",
                        "isolation_mode": worker.active_isolation,
                    }
                if ipc_error:
                    return {
                        "ok": False,
                        "stdout": "",
                        "stderr": "",
                        "return_value": None,
                        "tool_calls_count": broker.ops_used,
                        "elapsed_ms": elapsed_ms,
                        "error": ipc_error,
                        "isolation_mode": worker.active_isolation,
                    }
                return {
                    "ok": bool(result_frame.get("ok")),
                    "stdout": str(result_frame.get("stdout") or ""),
                    "stderr": str(result_frame.get("stderr") or ""),
                    "return_value": result_frame.get("return_value"),
                    "tool_calls_count": broker.ops_used,
                    "elapsed_ms": elapsed_ms,
                    "error": result_frame.get("error"),
                    "isolation_mode": worker.active_isolation,
                }
        finally:
            # A spawn that fails or is cancelled leaves no worker; touching it here
            # would replace the real exception (even CancelledError) with AttributeError.
            if worker is not None:
                worker.in_use = False

    async def evict(self, workspace_id: str, session_id: str | None = None) -> int:
        to_close: list[_WarmWorker] = []
        ws = str(workspace_id or "default")
        sid = str(session_id) if session_id is not None else None
        async with self._lock:
            for k in list(self._workers.keys()):
                if k[0] == ws and (sid is None or k[1] == sid):
                    to_close.append(self._workers.pop(k))
        if to_close:
            await asyncio.shield(
                asyncio.gather(*(self._destroy_worker(w) for w in to_close), return_exceptions=True)
            )
        return len(to_close)

    async def aclose_all(self) -> None:
        async with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        if workers:
            await asyncio.shield(
                asyncio.gather(*(self._destroy_worker(w) for w in workers), return_exceptions=True)
            )

    def stats(self) -> dict[str, Any]:
        return {
            "active_workers": len(self._workers),
            "max_workers": self.max_workers,
            "idle_ttl_s": self.idle_ttl_s,
            "hits": self._hits,
            "misses": self._misses,
            "recycles": self._recycles,
        }


_LOOP_POOLS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, WarmSandboxPool]" = weakref.WeakKeyDictionary()
_POOL_INSTANCE: WarmSandboxPool | None = None


def get_warm_ptc_pool() -> WarmSandboxPool:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        global _POOL_INSTANCE
        if _POOL_INSTANCE is None:
            _POOL_INSTANCE = WarmSandboxPool()
        return _POOL_INSTANCE
    pool = _LOOP_POOLS.get(loop)
    if pool is None:
        pool = WarmSandboxPool()
        _LOOP_POOLS[loop] = pool
    return pool


__all__ = ["WarmSandboxPool", "get_warm_ptc_pool"]
