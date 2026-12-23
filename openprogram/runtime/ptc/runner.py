"""Sandboxed child runner for multiplexed Programmatic Tool Calling (PTC)."""
from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal

_log = logging.getLogger(__name__)

from openprogram.runtime.ptc.broker import PTCToolBroker, PTCToolError
from openprogram.runtime.ptc.protocol import (
    MAX_FRAME_BYTES,
    MAX_OPS,
    MAX_OUTPUT_BYTES,
    MEMORY_LIMIT_MB,
    encode_reply,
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
import contextlib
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
    body = _read_exact(fd, length)
    if len(body) < length:
        raise EOFError("truncated frame")
    return json.loads(body.decode("utf-8"))


def _write_frame(fd: int, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8", "replace")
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
        try:
            async with self._write_lock:
                await asyncio.to_thread(_write_frame, _REQ_FD, {"id": req_id, "op": op, **params})
        except (TypeError, ValueError) as exc:  # it was not sent, so nothing will answer it
            self._pending.pop(req_id, None)
            return {"error": f"the call was not made: {type(exc).__name__}: {exc}"}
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
            return [{"ok": False, "error": "RPC_ERROR", "message": str(frame["error"])} for _ in items]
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


async def start_unsandboxed_windows(
    cmd: list[str], *, memory_limit_mb: int, **options: Any,
) -> tuple[asyncio.subprocess.Process, Any]:
    """Start an interpreter on the Windows host, and the owner that ends it with everything its code started.

    The interpreter and each program its code starts may commit ``memory_limit_mb``,
    as ``RLIMIT_AS`` limits each process on Linux. Nothing else confines the code.
    """
    from openprogram.host._platform.process_ownership import ProcessTreeOwner

    if memory_limit_mb > 0:
        # OpenBLAS (in NumPy and SciPy), MKL and OpenMP start a thread per logical
        # processor and commit a buffer of about 32 MB for each. A program in
        # which OpenBLAS gets none fails or hangs.
        options["env"] = {"OMP_NUM_THREADS": "4", **options["env"]}
    tree = ProcessTreeOwner(process_memory_bytes=max(0, int(memory_limit_mb)) * 1024 * 1024)
    return await tree.create_subprocess_exec(*cmd, **options), tree


async def _wait_for_exit(proc: asyncio.subprocess.Process, timeout_s: float) -> None:
    """Wait for the process alone; ``proc.wait()`` may also wait for programs that hold its output pipes."""
    process = proc._transport.get_extra_info("subprocess")
    try:
        await asyncio.to_thread(process.wait, timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise asyncio.TimeoutError from exc


def _child_env(req_w: int, resp_r: int, *, memory_limit_mb: int, timeout_s: float) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "SYSTEMROOT", "SYSTEMDRIVE"):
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


async def _cleanup_docker_container(container_name: str | None) -> None:
    cname = str(container_name or "").strip()
    if not cname:
        return
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return
    with contextlib.suppress(Exception):
        rm_proc = await asyncio.create_subprocess_exec(
            docker_bin,
            "rm",
            "-f",
            cname,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(rm_proc.wait(), timeout=2.0)


def _seen_inside(hidden: list[str], cwd: str) -> list[str]:
    """What the code may still read of the ``hidden`` folders: the Python it runs on, and its own working folder.

    An installation keeps its Python in the state folder, and so are the
    working folders of conversations without a project.
    """
    from openprogram.host._platform.dev_releases import read_by_children

    executable = os.path.abspath(sys.executable)
    bundle = executable.find(".app/Contents/MacOS/")
    program = executable[:bundle + len(".app")] if bundle >= 0 else os.path.dirname(executable)
    roots = [os.path.realpath(path) for path in (sys.prefix, sys.base_prefix, program, *read_by_children(), cwd)]
    folders = [os.path.realpath(folder) for folder in hidden]
    # A folder that is hidden itself, or lies around a hidden one, is not opened by standing in it.
    return [root for root in dict.fromkeys(roots)
            if any(root.startswith(folder + os.sep) for folder in folders)
            and not any(folder == root or folder.startswith(root + os.sep) for folder in folders)]


def _build_ptc_command(
    cwd: str | None,
    *,
    isolation_mode: str,
    require_isolation: bool,
    bootstrap: str = _CHILD_BOOTSTRAP,
    memory_limit_mb: int = MEMORY_LIMIT_MB,
    env_vars: dict[str, str] | None = None,
    container_name: str | None = None,
) -> tuple[list[str], str]:
    base_cmd = [sys.executable, "-I", "-B", "-X", "utf8", "-c", bootstrap]
    mode = str(isolation_mode or "os_sandbox").strip().lower()
    if mode not in {"os_sandbox", "host", "container"}:
        raise ValueError(f"unsupported PTC isolation_mode: {isolation_mode!r}")
    if mode == "host":
        return base_cmd, "host"

    eff_cwd = os.path.realpath(cwd or tempfile.gettempdir())
    if mode == "container":
        docker_bin = shutil.which("docker")
        if docker_bin:
            image = os.environ.get("OPENPROGRAM_PTC_CONTAINER_IMAGE", "python:3.12-slim").strip() or "python:3.12-slim"
            clean_cname = str(container_name or "").strip()
            cmd = [
                docker_bin,
                "run",
                "--rm",
                "--init",
                "-i",
                *(["--name", clean_cname] if clean_cname else []),
                "--network=none",
                "--read-only",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=128m",
                "--memory",
                f"{max(64, int(memory_limit_mb))}m",
                "--pids-limit=64",
                "-v",
                f"{eff_cwd}:{eff_cwd}",
                "-w",
                eff_cwd,
            ]
            for ek, ev in (env_vars or {}).items():
                cmd.extend(["-e", f"{ek}={ev}"])
            cmd.extend([image, "python", "-I", "-B", "-X", "utf8", "-c", bootstrap])
            return cmd, "container"
        if require_isolation:
            raise PTCIsolationError("Docker container runtime is unavailable for isolation_mode='container'")
        _log.warning("Docker container runtime unavailable; falling back to os_sandbox for PTC")
        mode = "os_sandbox"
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

    seen = _seen_inside(sensitive_ro_denies, eff_cwd)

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
            policy = SandboxPolicy(network=False, deny_read=extra_denies, allow_read=tuple(seen))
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
        for path in seen:
            cmd.extend(["--bind" if path == eff_cwd else "--ro-bind", path, path])
        cmd.extend(["--chdir", eff_cwd, "--", *base_cmd])
        return cmd, "os_sandbox"

    if require_isolation:
        raise PTCIsolationError("OS sandbox confinement (sandbox-exec or bwrap) is unavailable")
    _log.warning("PTC OS sandbox unavailable on %s; falling back to host", sys.platform)
    return base_cmd, "host"


async def _dispatch_broker_frame(
    broker: PTCToolBroker,
    frame: dict[str, Any],
    send_reply: Any,
) -> None:
    req_id = frame.get("id")
    op = frame.get("op")
    asked = frame.get("calls")
    calls = [
        (str(item.get("name") or ""), item.get("arguments"))
        for item in (asked if isinstance(asked, list) else ())
        if isinstance(item, dict)
    ]
    try:
        if op == "call_tool":
            res = await broker.call(str(frame.get("name") or ""), frame.get("arguments"))
            await send_reply({"id": req_id, "result": res})
        elif op == "call_batch":
            await send_reply({"id": req_id, "results": await broker.call_batch(calls)})
        else:
            await send_reply({"id": req_id, "error": f"unknown op: {op}"})
    except Exception as exc:
        refused = isinstance(exc, PTCToolError)
        err_item = {
            "ok": False,
            "error": exc.code if refused else type(exc).__name__,
            "message": exc.message if refused else str(exc),
        }
        if op == "call_batch":
            # One for each call, as the code expects, but not for any number a sandbox may come up with.
            await send_reply({"id": req_id, "results": [err_item] * max(1, min(len(calls), 10 * MAX_OPS))})
        else:
            await send_reply({"id": req_id, "result": err_item})


_MESH_RETURN_MARKER = "__OP_PTC_RES__:"
_CONTAINER_FRAME_PREFIX = "__OP_PTC_FRAME__:"

_CONTAINER_COLD_BOOTSTRAP = r"""
import ast
import asyncio
import contextlib
import io
import json
import os
import sys
import threading

_PREFIX = "__OP_PTC_FRAME__:"
_REAL_OUT = sys.__stdout__
_REAL_IN = sys.stdin
if sys.platform == "win32":
    # A program the code starts inherits fd 0. Windows holds it up at its first
    # look at that pipe for as long as this process waits for a line there, so
    # it gets the null device and the pipe moves to a descriptor of its own.
    _REAL_IN = os.fdopen(os.dup(0), encoding="utf-8")
    _null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(_null, 0)
    os.close(_null)
_MAX_OUT = int(os.environ.pop("OPENPROGRAM_PTC_MAX_OUTPUT", str(65536)))
_MAX_FRAME = int(os.environ.pop("OPENPROGRAM_PTC_MAX_FRAME", str(65536)))


def _clip(text: str) -> str:
    if len(text) > _MAX_OUT:
        return text[:_MAX_OUT] + "\n...(truncated)"
    return text


def _encoded(payload: dict) -> str:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8", "replace")
    if len(body) > _MAX_FRAME:
        raise ValueError(f"PTC frame too large: {len(body)} bytes > {_MAX_FRAME}")
    return body.decode("utf-8")


def _write_msg(payload: dict) -> None:
    _REAL_OUT.write(_PREFIX + _encoded(payload) + "\n")
    _REAL_OUT.flush()


def _write_done(payload: dict) -> None:
    # The end of the run always goes out: without the value when that is too long, at the worst with the reason only.
    too_long = {
        "op": "done",
        "ok": False,
        "tool_calls_count": payload["tool_calls_count"],
        "error": f"PTCReturnTooLarge: payload exceeds frame limit ({_MAX_FRAME} bytes)",
    }
    for answer in (payload, {**too_long, "stdout": payload["stdout"], "stderr": payload["stderr"]}, too_long):
        try:
            return _write_msg(answer)
        except ValueError:
            pass


class _ContainerToolsProxy:
    def __init__(self, loop):
        self._loop = loop
        self._pending = {}
        self._next_id = 1
        self._tool_calls = 0
        self._result = None
        self._has_result = False
        self._code_fut = loop.create_future()
        self._write_lock = threading.Lock()

    def _pump_stdin(self):
        try:
            for line in _REAL_IN:
                raw = line.strip()
                if not raw:
                    continue
                msg = json.loads(raw)
                if msg.get("op") == "exec":
                    if not self._code_fut.done():
                        self._loop.call_soon_threadsafe(self._code_fut.set_result, str(msg.get("code") or ""))
                    continue
                req_id = msg.get("id")
                fut = self._pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    self._loop.call_soon_threadsafe(fut.set_result, msg)
        except Exception as exc:
            if not self._code_fut.done():
                self._loop.call_soon_threadsafe(self._code_fut.set_exception, exc)
            for req_id in list(self._pending.keys()):
                fut = self._pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    self._loop.call_soon_threadsafe(fut.set_exception, exc)

    def set_result(self, value):
        self._result = value
        self._has_result = True
        return value

    async def _rpc(self, op, **params):
        rid = self._next_id
        self._next_id += 1
        fut = self._loop.create_future()
        self._pending[rid] = fut
        try:
            with self._write_lock:
                _write_msg({"id": rid, "op": op, **params})
        except (TypeError, ValueError) as exc:  # it was not sent, so nothing will answer it
            self._pending.pop(rid, None)
            return {"error": f"the call was not made: {type(exc).__name__}: {exc}"}
        return await fut

    async def call(self, tool_name: str, **arguments):
        self._tool_calls += 1
        reply = await self._rpc("call_tool", name=tool_name, arguments=dict(arguments or {}))
        if "error" in reply and "result" not in reply:
            return {"ok": False, "error": "RPC_ERROR", "message": str(reply["error"])}
        return reply.get("result") if "result" in reply else reply

    async def batch(self, calls):
        items = [{"name": n, "arguments": dict(a or {})} for n, a in calls]
        self._tool_calls += len(items)
        reply = await self._rpc("call_batch", calls=items)
        if "error" in reply and "results" not in reply:
            return [{"ok": False, "error": "RPC_ERROR", "message": str(reply["error"])} for _ in items]
        return reply.get("results") if "results" in reply else reply


def _compile_entry(src: str):
    tree = ast.parse(src, filename="<ptc-container>", mode="exec")
    body = list(tree.body)
    if body and isinstance(body[-1], ast.Expr):
        body[-1] = ast.Return(value=body[-1].value)
    elif not body:
        body = [ast.Return(value=ast.Constant(value=None))]
    fn_def = ast.AsyncFunctionDef(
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
        body=body,
        decorator_list=[],
        returns=None,
        type_params=[],
    )
    mod = ast.Module(body=[fn_def], type_ignores=[])
    ast.fix_missing_locations(mod)
    ns = {}
    exec(compile(mod, "<ptc-container>", "exec"), ns, ns)
    return ns["__ptc_main__"]


async def _run():
    loop = asyncio.get_running_loop()
    proxy = _ContainerToolsProxy(loop)
    threading.Thread(target=proxy._pump_stdin, daemon=True).start()
    code = await proxy._code_fut
    out_buf, err_buf = io.StringIO(), io.StringIO()
    try:
        fn = _compile_entry(code)
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            ret = await fn(proxy)
        final_val = proxy._result if proxy._has_result else ret
        try:
            json.dumps(final_val)
        except TypeError:
            final_val = str(final_val)
        payload = {
            "op": "done",
            "ok": True,
            "return_value": final_val,
            "tool_calls_count": proxy._tool_calls,
            "stdout": _clip(out_buf.getvalue()),
            "stderr": _clip(err_buf.getvalue()),
        }
    except BaseException as exc:
        payload = {
            "op": "done",
            "ok": False,
            "tool_calls_count": proxy._tool_calls,
            "error": f"{type(exc).__name__}: {exc}",
            "stdout": _clip(out_buf.getvalue()),
            "stderr": _clip(err_buf.getvalue()),
        }
    with proxy._write_lock:
        _write_done(payload)


asyncio.run(_run())
"""


def _ends_its_calls(run: Callable[..., Awaitable[PTCResult]]) -> Callable[..., Awaitable[PTCResult]]:
    """``run``, with the calls its code left running ended once it is over, however that came about."""
    @functools.wraps(run)
    async def run_and_end(code: str, *, broker: PTCToolBroker, **options: Any) -> PTCResult:
        try:
            return await run(code, broker=broker, **options)
        finally:
            await broker.end_calls()
    return run_and_end


@_ends_its_calls
async def run_ptc_code(
    code: str,
    *,
    broker: PTCToolBroker,
    cwd: str | None = None,
    timeout_s: float = 30.0,
    memory_limit_mb: int = MEMORY_LIMIT_MB,
    isolation_mode: Literal["os_sandbox", "host", "container"] | None = None,
    require_isolation: bool = False,
    workspace_id: str | None = None,
    session_id: str | None = None,
    use_warm_pool: bool | None = None,
    mesh_node_id: str | None = None,
) -> PTCResult:
    """Execute Python *code* in an OS-sandbox-isolated, container, or mesh interpreter with tool RPC."""
    started = time.monotonic()
    eff_mode = isolation_mode or os.environ.get("OPENPROGRAM_PTC_ISOLATION", "os_sandbox")
    if mesh_node_id is not None and str(mesh_node_id).strip():
        target_nid = str(mesh_node_id).strip()
        from openprogram.host.backend.mesh import MeshExecutionBackend, get_mesh_ptc_rpc_hook

        ptc_hook = get_mesh_ptc_rpc_hook()
        if ptc_hook is not None:
            hook_res = ptc_hook(target_nid, code, broker, timeout_s, _dispatch_broker_frame)
            if asyncio.iscoroutine(hook_res) or hasattr(hook_res, "__await__"):
                hook_res = await hook_res
            if isinstance(hook_res, PTCResult):
                return hook_res
            if isinstance(hook_res, dict):
                return PTCResult(
                    ok=bool(hook_res.get("ok")),
                    stdout=str(hook_res.get("stdout") or ""),
                    stderr=str(hook_res.get("stderr") or ""),
                    return_value=hook_res.get("return_value"),
                    tool_calls_count=int(hook_res.get("tool_calls_count") or getattr(broker, "ops_used", 0) or 0),
                    elapsed_ms=(time.monotonic() - started) * 1000,
                    error=hook_res.get("error"),
                    isolation_mode=f"mesh:{target_nid}",
                )

        # Deterministic broker-mediated host-tool RPC loop over MeshExecutionBackend
        import base64
        import shlex

        backend = MeshExecutionBackend(target_nid, project_id=workspace_id or "default", timeout_s=timeout_s)
        code_b64 = base64.b64encode(code.encode("utf-8")).decode("ascii")
        memo_results: dict[int, Any] = {}
        max_rounds = max(1, min(32, int(getattr(broker, "_max_ops", 16)) + 1))
        for _round in range(max_rounds):
            memo_b64 = base64.b64encode(
                json.dumps(memo_results, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
            ).decode("ascii")
            wrapper = (
                "import ast, asyncio, base64, json, sys\n"
                + f"_code = base64.b64decode({code_b64!r}).decode('utf-8')\n"
                + f"_memo = json.loads(base64.b64decode({memo_b64!r}).decode('utf-8'))\n"
                + "class _NeedHostTool(BaseException): pass\n"
                + "class _MeshToolsProxy:\n"
                + "    def __init__(self):\n"
                + "        self._idx = 0\n"
                + "        self._ret = None\n"
                + "    def set_result(self, v): self._ret = v\n"
                + "    async def _call(self, op, payload):\n"
                + "        k = str(self._idx)\n"
                + "        self._idx += 1\n"
                + "        if k in _memo:\n"
                + "            item = _memo[k]\n"
                + "            if 'error' in item and 'result' not in item and 'results' not in item:\n"
                + "                raise RuntimeError(str(item.get('error') or 'PTC tool failed'))\n"
                + "            if op == 'call_batch': return item.get('results')\n"
                + "            return item.get('result')\n"
                + "        pkt = {'id': k, 'op': op, **payload}\n"
                + f"        sys.stdout.write('\\n{_CONTAINER_FRAME_PREFIX}' + json.dumps(pkt, ensure_ascii=False, separators=(',',':'), default=str) + '\\n')\n"
                + "        sys.stdout.flush()\n"
                + "        raise _NeedHostTool()\n"
                + "    async def call(self, tool_name, **arguments):\n"
                + "        return await self._call('call_tool', {'name': str(tool_name), 'arguments': dict(arguments or {})})\n"
                + "    def __getattr__(self, name):\n"
                + "        async def _fn(**kw): return await self._call('call_tool', {'name': name, 'arguments': kw})\n"
                + "        return _fn\n"
                + "    async def batch(self, calls):\n"
                + "        items = [{'name': str(n), 'arguments': dict(a or {})} for n, a in calls]\n"
                + "        return await self._call('call_batch', {'calls': items})\n"
                + "async def _run_mesh():\n"
                + "    tools = _MeshToolsProxy()\n"
                + "    _tree = ast.parse(_code, filename='<ptc-mesh>', mode='exec')\n"
                + "    _body = list(_tree.body)\n"
                + "    if _body and isinstance(_body[-1], ast.Expr):\n"
                + "        _body[-1] = ast.Return(value=_body[-1].value)\n"
                + "    elif not _body:\n"
                + "        _body = [ast.Return(value=ast.Constant(value=None))]\n"
                + "    _fn = ast.AsyncFunctionDef(name='__ptc_entry__', args=ast.arguments(posonlyargs=[], args=[ast.arg(arg='tools')], vararg=None, kwonlyargs=[], kw_defaults=[], kwarg=None, defaults=[]), body=_body, decorator_list=[], returns=None, type_params=[])\n"
                + "    _mod = ast.Module(body=[_fn], type_ignores=[])\n"
                + "    ast.fix_missing_locations(_mod)\n"
                + "    _env = {'tools': tools, '__builtins__': __builtins__}\n"
                + "    exec(compile(_mod, '<ptc-mesh>', 'exec'), _env, _env)\n"
                + "    try:\n"
                + "        _ret = await _env['__ptc_entry__'](tools)\n"
                + "        if _ret is None: _ret = tools._ret\n"
                + "        sys.stdout.write('\\n' + "
                + repr(_MESH_RETURN_MARKER)
                + " + json.dumps(_ret, ensure_ascii=False, separators=(',',':'), default=str) + '\\n')\n"
                + "    except _NeedHostTool:\n"
                + "        pass\n"
                + "asyncio.run(_run_mesh())\n"
            )
            # A Windows peer runs exactly this command in OpenProgram's own
            # interpreter (``remote_ops._sent_python``); it has no python3.
            remote_py = shlex.quote(os.environ.get("OPENPROGRAM_MESH_PYTHON", "python3").strip() or "python3")
            res = await asyncio.to_thread(
                backend.run, f"{remote_py} -I -B -X utf8 -c {shlex.quote(wrapper)}", timeout=timeout_s
            )
            raw_out = str(res.stdout or "")
            pending_req: dict[str, Any] | None = None
            ret_val: Any = None
            has_done = False
            out_lines: list[str] = []
            for ln in raw_out.splitlines():
                if ln.startswith(_CONTAINER_FRAME_PREFIX):
                    with contextlib.suppress(ValueError):
                        pending_req = json.loads(ln[len(_CONTAINER_FRAME_PREFIX):])
                elif ln.startswith(_MESH_RETURN_MARKER):
                    has_done = True
                    with contextlib.suppress(ValueError):
                        ret_val = json.loads(ln[len(_MESH_RETURN_MARKER):])
                else:
                    out_lines.append(ln)
            if pending_req is not None and not has_done:
                captured_reply: dict[str, Any] = {}

                async def _cap_reply(payload: dict[str, Any], *, _out: dict[str, Any] = captured_reply) -> None:
                    _out.update(payload)

                await _dispatch_broker_frame(broker, pending_req, _cap_reply)
                call_key = int(pending_req.get("id") or len(memo_results))
                memo_results[call_key] = captured_reply
                continue

            elapsed = (time.monotonic() - started) * 1000
            clean_out = "\n".join(out_lines)
            return PTCResult(
                ok=res.exit_code == 0,
                stdout=_bounded_text(clean_out.encode("utf-8")),
                stderr=_bounded_text(str(res.stderr or "").encode("utf-8")),
                return_value=ret_val,
                tool_calls_count=int(getattr(broker, "ops_used", 0) or 0),
                elapsed_ms=elapsed,
                error=(None if res.exit_code == 0 else (res.stderr or f"mesh exit {res.exit_code}")),
                isolation_mode=f"mesh:{target_nid}",
            )
        return PTCResult(
            ok=False,
            stdout="",
            stderr="",
            return_value=None,
            tool_calls_count=int(getattr(broker, "ops_used", 0) or 0),
            elapsed_ms=(time.monotonic() - started) * 1000,
            error="remote mesh PTC exceeded maximum host-tool roundtrips",
            isolation_mode=f"mesh:{target_nid}",
        )

    warm_enabled = (
        (use_warm_pool is True)
        or (
            use_warm_pool is not False
            and os.environ.get("OPENPROGRAM_PTC_WARM_POOL", "1").strip().lower() not in {"0", "false", "off"}
        )
    )
    req_obj = getattr(broker, "_req", None)
    eff_ws = (
        str(workspace_id).strip()
        if isinstance(workspace_id, str) and workspace_id.strip()
        else str(getattr(req_obj, "workspace_id", None) or "default")
    )
    eff_sid = (
        str(session_id).strip()
        if isinstance(session_id, str) and session_id.strip()
        else str(getattr(req_obj, "session_id", None) or "")
    )
    if warm_enabled and eff_sid:
        from openprogram.runtime.ptc.pool import get_warm_ptc_pool

        warm_res: dict[str, Any] | None = None
        try:
            warm_res = await get_warm_ptc_pool().execute(
                code,
                broker=broker,
                dispatcher=lambda frame, reply: _dispatch_broker_frame(broker, frame, reply),
                workspace_id=eff_ws,
                session_id=eff_sid,
                cwd=cwd,
                timeout_s=timeout_s,
                memory_limit_mb=memory_limit_mb,
                eff_mode=eff_mode,
                require_isolation=require_isolation,
            )
        except (PTCIsolationError, ValueError):
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.debug("warm PTC pool unavailable, falling back to cold worker: %s", exc)
            warm_res = None
        if warm_res is not None:
            return PTCResult(**warm_res)

    cmd, active_isolation = _build_ptc_command(
        cwd,
        isolation_mode=eff_mode,
        require_isolation=require_isolation,
        memory_limit_mb=memory_limit_mb,
    )
    if active_isolation == "container" or sys.platform == "win32":
        is_container = active_isolation == "container"
        cname = f"op_ptc_{uuid.uuid4().hex[:12]}" if is_container else None
        c_cmd, _ = _build_ptc_command(
            cwd,
            isolation_mode=active_isolation,
            require_isolation=require_isolation,
            bootstrap=_CONTAINER_COLD_BOOTSTRAP,
            memory_limit_mb=memory_limit_mb,
            env_vars={
                "OPENPROGRAM_PTC_MAX_OUTPUT": str(MAX_OUTPUT_BYTES),
                "OPENPROGRAM_PTC_MAX_FRAME": str(MAX_FRAME_BYTES),
            }
            if is_container
            else None,
            container_name=cname,
        )
        spawn_env = None
        if not is_container:
            spawn_env = _child_env(-1, -1, memory_limit_mb=memory_limit_mb, timeout_s=timeout_s)
            spawn_env["OPENPROGRAM_PTC_MAX_OUTPUT"] = str(MAX_OUTPUT_BYTES)
            spawn_env["OPENPROGRAM_PTC_MAX_FRAME"] = str(MAX_FRAME_BYTES)
        spawn_options: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": cwd or None,
            "env": spawn_env,
            "limit": MAX_FRAME_BYTES + 4096,
        }
        tree = None
        if is_container:
            proc = await asyncio.create_subprocess_exec(*c_cmd, **spawn_options)
        else:
            proc, tree = await start_unsandboxed_windows(
                c_cmd, memory_limit_mb=memory_limit_mb, **spawn_options)
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        exited = False
        stdin_lock = asyncio.Lock()
        rpc_tasks: set[asyncio.Task[Any]] = set()

        async def _send_container_reply(reply_payload: dict[str, Any]) -> None:
            if proc.returncode is not None or proc.stdin.is_closing():
                return
            wire = encode_reply(reply_payload) + b"\n"
            async with stdin_lock:
                with contextlib.suppress(Exception):
                    proc.stdin.write(wire)
                    await proc.stdin.drain()

        async def _pump_container() -> tuple[dict[str, Any], list[str]]:
            done_msg: dict[str, Any] = {}
            extra_stdout: list[str] = []
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                line_s = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line_s.startswith(_CONTAINER_FRAME_PREFIX):
                    extra_stdout.append(line_s)
                    continue
                try:
                    msg = json.loads(line_s[len(_CONTAINER_FRAME_PREFIX):])
                except ValueError:
                    continue
                if msg.get("op") == "done":
                    done_msg = msg
                    break
                t = asyncio.create_task(_dispatch_broker_frame(broker, msg, _send_container_reply))
                rpc_tasks.add(t)
                t.add_done_callback(rpc_tasks.discard)
            return done_msg, extra_stdout

        stderr_task = asyncio.create_task(proc.stderr.read())
        try:
            init_wire = (json.dumps({"op": "exec", "code": code}, ensure_ascii=False) + "\n").encode("utf-8")
            async with stdin_lock:
                proc.stdin.write(init_wire)
                await proc.stdin.drain()
            done_frame, stray_out = await asyncio.wait_for(_pump_container(), timeout=max(0.1, float(timeout_s)))
            with contextlib.suppress(Exception):
                proc.stdin.close()
            if done_frame and tree is not None:
                # The code ended by itself, so a program it left running goes
                # on. It may hold the output pipes.
                await _wait_for_exit(proc, 2.0)
                exited = True
                tree.release()
                await asyncio.wait({stderr_task}, timeout=0.5)
                stderr_b = stderr_task.result() if stderr_task.done() else b""
            else:
                stderr_b = await asyncio.wait_for(stderr_task, timeout=2.0)
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            if done_frame:
                c_out = str(done_frame.get("stdout") or "")
                if stray_out:
                    c_out = ("\n".join(stray_out) + ("\n" + c_out if c_out else ""))
                c_err_s = str(done_frame.get("stderr") or "") or _bounded_text(stderr_b)
                return PTCResult(
                    ok=bool(done_frame.get("ok")),
                    stdout=_bounded_text(c_out.encode("utf-8")),
                    stderr=_bounded_text(c_err_s.encode("utf-8")),
                    return_value=done_frame.get("return_value"),
                    tool_calls_count=int(done_frame.get("tool_calls_count") or 0),
                    elapsed_ms=(time.monotonic() - started) * 1000,
                    error=done_frame.get("error"),
                    isolation_mode=active_isolation,
                )
            c_err = None if proc.returncode == 0 else (_bounded_text(stderr_b).strip() or f"container exited {proc.returncode}")
            return PTCResult(
                ok=(proc.returncode == 0),
                stdout=_bounded_text("\n".join(stray_out).encode("utf-8")),
                stderr=_bounded_text(stderr_b),
                return_value=None,
                tool_calls_count=int(getattr(broker, "ops_used", 0) or 0),
                elapsed_ms=(time.monotonic() - started) * 1000,
                error=c_err,
                isolation_mode=active_isolation,
            )
        except asyncio.TimeoutError:
            return PTCResult(
                ok=False,
                stdout="",
                stderr="",
                return_value=None,
                tool_calls_count=int(getattr(broker, "ops_used", 0) or 0),
                elapsed_ms=(time.monotonic() - started) * 1000,
                error=f"PTC sandbox timed out after {timeout_s}s",
                isolation_mode=active_isolation,
            )
        finally:
            for t in (*rpc_tasks, stderr_task):
                t.cancel()
            try:
                if tree is not None:
                    tree.terminate()
                if proc.returncode is None and not exited:
                    proc.kill()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
            finally:
                if cname:
                    await asyncio.shield(_cleanup_docker_container(cname))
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
        await _dispatch_broker_frame(broker, frame, _send_reply)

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
