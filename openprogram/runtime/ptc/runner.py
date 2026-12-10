"""Sandboxed child runner for multiplexed Programmatic Tool Calling (PTC)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Literal

_log = logging.getLogger(__name__)

from openprogram.runtime.ptc.broker import PTCToolBroker, PTCToolError
from openprogram.runtime.ptc.protocol import (
    MAX_FRAME_BYTES,
    MAX_OUTPUT_BYTES,
    read_frame_fd,
    write_frame_fd,
)

# Pure stdlib child bootstrap executed under `python -I -B -X utf8 -c`.
# AST-wraps user code into `async def __ptc_main__(tools):` so top-level
# `await`, `return <value>`, multi-line triple-quoted strings, and `tools.set_result(...)`
# all work without fragile text indentation.
_CHILD_BOOTSTRAP = r"""
import ast
import asyncio
import json
import os
import struct
import sys
import threading

_HEADER = struct.Struct("!I")
_REQ_FD = int(os.environ.pop("OPENPROGRAM_PTC_REQ_FD"))
_RESP_FD = int(os.environ.pop("OPENPROGRAM_PTC_RESP_FD"))
_MEM_MB = int(os.environ.pop("OPENPROGRAM_PTC_MEM_MB", "0") or "0")
_CPU_S = int(os.environ.pop("OPENPROGRAM_PTC_CPU_S", "0") or "0")
_MAX_FRAME = int(os.environ.pop("OPENPROGRAM_PTC_MAX_FRAME", str(2 * 1024 * 1024)))

try:
    import resource
    if _CPU_S > 0:
        resource.setrlimit(resource.RLIMIT_CPU, (_CPU_S, _CPU_S))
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


class _ToolsProxy:
    def __init__(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        self._next_id = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._write_lock = asyncio.Lock()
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
            await asyncio.to_thread(_write_frame, _REQ_FD, {"id": req_id, "op": op, **params})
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

    def _pump_responses(self) -> None:
        err: BaseException = EOFError("broker disconnected")
        try:
            while True:
                frame = _read_frame(_RESP_FD)
                if frame is None:
                    return
                req_id = frame.get("id")
                fut = self._pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    self._loop.call_soon_threadsafe(fut.set_result, frame)
        except Exception as exc:
            err = exc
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
    return ns["__ptc_main__"]


async def _main():
    code = sys.stdin.read()
    loop = asyncio.get_running_loop()
    proxy = _ToolsProxy(loop)
    reader_thread = threading.Thread(target=proxy._pump_responses, daemon=True)
    reader_thread.start()
    try:
        fn = _compile_entry(code)
        ret = await fn(proxy)
        final_val = proxy._result if proxy._has_explicit_result else ret
        async with proxy._write_lock:
            await asyncio.to_thread(_write_frame, _REQ_FD, {"op": "done", "ok": True, "return_value": final_val})
    except BaseException as exc:
        async with proxy._write_lock:
            await asyncio.to_thread(
                _write_frame,
                _REQ_FD,
                {"op": "done", "ok": False, "error": f"{type(exc).__name__}: {exc}"},
            )
    finally:
        try:
            os.close(_REQ_FD)
        except OSError:
            pass


asyncio.run(_main())
"""


class PTCIsolationError(RuntimeError):
    """Raised when ``require_isolation=True`` is requested and OS sandbox confinement is unavailable."""


@dataclass(frozen=True)
class PTCResult:
    ok: bool
    stdout: str
    stderr: str
    return_value: Any
    tool_calls_count: int
    elapsed_ms: float
    error: str | None = None
    isolation_mode: str = "host"


def _child_env(req_w: int, resp_r: int, *, memory_limit_mb: int, timeout_s: float) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "SYSTEMROOT"):
        if key in os.environ:
            env[key] = os.environ[key]
    env["OPENPROGRAM_PTC_REQ_FD"] = str(req_w)
    env["OPENPROGRAM_PTC_RESP_FD"] = str(resp_r)
    env["OPENPROGRAM_PTC_MEM_MB"] = str(max(0, int(memory_limit_mb)))
    env["OPENPROGRAM_PTC_CPU_S"] = str(max(1, int(timeout_s) + 1))
    env["OPENPROGRAM_PTC_MAX_FRAME"] = str(MAX_FRAME_BYTES)
    return env


def _bounded_text(data: bytes) -> str:
    if len(data) > MAX_OUTPUT_BYTES:
        return data[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace") + "\n...(truncated)"
    return data.decode("utf-8", errors="replace")


def _build_ptc_command(
    cwd: str | None,
    *,
    isolation_mode: str,
    require_isolation: bool,
) -> tuple[list[str], str]:
    base_cmd = [sys.executable, "-I", "-B", "-X", "utf8", "-c", _CHILD_BOOTSTRAP]
    mode = str(isolation_mode or "os_sandbox").strip().lower()
    if mode not in {"os_sandbox", "host"}:
        raise ValueError(f"unsupported PTC isolation_mode: {isolation_mode!r}")
    if mode == "host":
        return base_cmd, "host"

    eff_cwd = os.path.realpath(cwd or tempfile.gettempdir())
    sensitive_ro_denies: list[str] = [
        os.path.expanduser("~/.openprogram"),
        os.path.expanduser("~/.openprogram-dev"),
        os.path.expanduser("~/.ssh"),
        os.path.expanduser("~/.aws"),
        os.path.expanduser("~/.gnupg"),
        os.path.expanduser("~/.config/gcloud"),
    ]
    try:
        from openprogram.state.paths import get_state_dir

        sdir = str(get_state_dir())
        if sdir not in sensitive_ro_denies:
            sensitive_ro_denies.append(sdir)
    except Exception as exc:
        _log.debug("get_state_dir unavailable for PTC deny_read: %s", exc)

    if sys.platform == "darwin" and os.path.exists("/usr/bin/sandbox-exec"):
        try:
            from openprogram.host.sandbox import (
                DEFAULT_DENY_READ,
                SandboxPolicy,
                _seatbelt_profile,
            )

            extra_denies = tuple(
                dict.fromkeys(
                    (
                        *DEFAULT_DENY_READ,
                        *(
                            pat
                            for d in sensitive_ro_denies
                            if d and d.rstrip("/")
                            for pat in (d.rstrip("/"), f"{d.rstrip('/')}/**")
                        ),
                    )
                )
            )
            policy = SandboxPolicy(network=False, deny_read=extra_denies)
            profile = _seatbelt_profile(eff_cwd, policy, private_tmp=True, allow_subprocesses=False)
            return ["/usr/bin/sandbox-exec", "-p", profile, *base_cmd], "os_sandbox"
        except Exception as exc:
            if require_isolation:
                raise PTCIsolationError(f"macOS OS sandbox setup failed: {exc}") from exc
            _log.warning("PTC OS sandbox unavailable on macOS; falling back to host: %s", exc)
            return base_cmd, "host"

    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        cmd = [
            "bwrap",
            "--new-session",
            "--die-with-parent",
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
            "--unshare-net",
            "--cap-drop", "ALL",
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
            "--bind", eff_cwd, eff_cwd,
        ]
        for sens in sensitive_ro_denies:
            if os.path.isdir(sens) and not sens.startswith(eff_cwd):
                cmd.extend(["--tmpfs", sens])
        cmd.extend(["--chdir", eff_cwd, "--", *base_cmd])
        return cmd, "os_sandbox"

    if require_isolation:
        raise PTCIsolationError("OS sandbox confinement (sandbox-exec or bwrap) is unavailable")
    _log.warning("PTC OS sandbox unavailable on %s; falling back to host", sys.platform)
    return base_cmd, "host"


async def run_ptc_code(
    code: str,
    *,
    broker: PTCToolBroker,
    cwd: str | None = None,
    timeout_s: float = 30.0,
    memory_limit_mb: int = 512,
    isolation_mode: Literal["os_sandbox", "host"] | None = None,
    require_isolation: bool = False,
) -> PTCResult:
    """Execute Python *code* in an OS-sandbox-isolated interpreter with multiplexed tool RPC."""
    started = time.monotonic()
    eff_mode = isolation_mode or os.environ.get("OPENPROGRAM_PTC_ISOLATION", "os_sandbox")
    cmd, active_isolation = _build_ptc_command(
        cwd,
        isolation_mode=eff_mode,
        require_isolation=require_isolation,
    )
    req_r, req_w = os.pipe()
    resp_r, resp_w = os.pipe()
    write_lock = asyncio.Lock()
    terminal_payload: dict[str, Any] = {}
    proc: asyncio.subprocess.Process | None = None
    pump_tasks: set[asyncio.Task[Any]] = set()

    async def _send_reply(payload: dict[str, Any]) -> None:
        async with write_lock:
            try:
                await asyncio.to_thread(write_frame_fd, resp_w, payload)
            except OSError:
                pass

    async def _handle_rpc(frame: dict[str, Any]) -> None:
        req_id = frame.get("id")
        op = frame.get("op")
        try:
            if op == "call_tool":
                res = await broker.call(str(frame.get("name") or ""), frame.get("arguments"))
                await _send_reply({"id": req_id, "result": res})
            elif op == "call_batch":
                calls = [
                    (str(item.get("name") or ""), item.get("arguments"))
                    for item in (frame.get("calls") or ())
                    if isinstance(item, dict)
                ]
                results = await broker.call_batch(calls)
                await _send_reply({"id": req_id, "results": results})
            else:
                await _send_reply({"id": req_id, "error": f"unknown op: {op}"})
        except PTCToolError as exc:
            err_item = {"ok": False, "error": exc.code, "message": exc.message}
            if op == "call_batch":
                await _send_reply({"id": req_id, "results": [err_item]})
            else:
                await _send_reply({"id": req_id, "result": err_item})
        except Exception as exc:
            err_item = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
            if op == "call_batch":
                await _send_reply({"id": req_id, "results": [err_item]})
            else:
                await _send_reply({"id": req_id, "result": err_item})

    async def _pump_requests() -> None:
        while True:
            frame = await asyncio.to_thread(read_frame_fd, req_r)
            if frame is None:
                return
            if frame.get("op") == "done":
                terminal_payload.update(frame)
                return
            task = asyncio.create_task(_handle_rpc(frame))
            pump_tasks.add(task)
            task.add_done_callback(pump_tasks.discard)

    env = _child_env(req_w, resp_r, memory_limit_mb=memory_limit_mb, timeout_s=timeout_s)
    env["OPENPROGRAM_PTC_MAX_FRAME"] = str(MAX_FRAME_BYTES)
    pump_task: asyncio.Task[Any] | None = None
    timed_out = False
    pump_error: str | None = None
    stdout_b = b""
    stderr_b = b""
    try:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd or None,
                env=env,
                pass_fds=(req_w, resp_r),
            )
        finally:
            for fd in (req_w, resp_r):
                try:
                    os.close(fd)
                except OSError:
                    pass

        pump_task = asyncio.create_task(_pump_requests())
        assert proc.stdin is not None
        proc.stdin.write(code.encode("utf-8"))
        await proc.stdin.drain()
        proc.stdin.close()

        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=max(0.1, float(timeout_s)),
            )
        except asyncio.TimeoutError:
            timed_out = True
            if proc.returncode is None:
                proc.kill()
                stdout_b, stderr_b = await proc.communicate()
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
                await proc.communicate()
            raise

        if not timed_out:
            try:
                await asyncio.wait_for(pump_task, timeout=2.0)
            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, EOFError, ValueError) as exc:
                pump_error = f"PTC IPC error ({type(exc).__name__}): {exc}"
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await proc.communicate()
            except ProcessLookupError:
                pass
        if pump_task is not None:
            if not pump_task.done():
                pump_task.cancel()
            await asyncio.gather(pump_task, return_exceptions=True)
        for t in list(pump_tasks):
            t.cancel()
        if pump_tasks:
            await asyncio.gather(*pump_tasks, return_exceptions=True)
        for fd in (req_r, resp_w):
            try:
                os.close(fd)
            except OSError:
                pass

    elapsed_ms = (time.monotonic() - started) * 1000
    stdout = _bounded_text(stdout_b)
    stderr = _bounded_text(stderr_b)
    if timed_out:
        return PTCResult(
            ok=False,
            stdout=stdout,
            stderr=stderr,
            return_value=None,
            tool_calls_count=broker.ops_used,
            elapsed_ms=elapsed_ms,
            error=f"PTC execution timed out after {timeout_s}s",
            isolation_mode=active_isolation,
        )
    if pump_error:
        return PTCResult(
            ok=False,
            stdout=stdout,
            stderr=stderr,
            return_value=None,
            tool_calls_count=broker.ops_used,
            elapsed_ms=elapsed_ms,
            error=pump_error,
            isolation_mode=active_isolation,
        )
    ok = bool(terminal_payload.get("ok")) and (proc.returncode == 0)
    err = terminal_payload.get("error")
    if not ok and not err and proc.returncode != 0:
        err = stderr.strip() or f"PTC child exited {proc.returncode}"
    ret = terminal_payload.get("return_value")
    # Also unwrap single result dict JSON cleanly
    try:
        json.dumps(ret)
    except TypeError:
        ret = str(ret)
    return PTCResult(
        ok=ok,
        stdout=stdout,
        stderr=stderr,
        return_value=ret,
        tool_calls_count=broker.ops_used,
        elapsed_ms=elapsed_ms,
        error=err,
        isolation_mode=active_isolation,
    )
