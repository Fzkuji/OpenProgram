"""Files added to a project folder from the file tree.

``POST /api/files/upload?project_id=…&path=…`` streams one file's bytes to
a project-relative path. The browser reads the file, so no local path
crosses the wire and nothing outside the project is opened. Missing parent
folders are created (a folder arrives as its files). A name that is taken is
refused with ``EXISTS``; with ``replace=1`` the file that has it moves to the
trash. ``POST /api/files/upload/check`` says beforehand which names are taken.

The folder of a project in a WSL distribution, on an SSH host or on a paired
computer is on that machine. Each piece goes on to it as it arrives, through the machine's shell
(``files.remote.incoming``), so the browser's progress is that of the whole
way. A request that ends early leaves no part of the file in either place.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import tempfile
from collections.abc import AsyncIterator

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from openprogram.host._platform.filesystem import (
    deep_directory, filesystem_path, publish_new_file, renamed_by_windows,
)

MAX_UPLOAD_BYTES = 1024 * 1024 * 1024
#: The most names one check looks at.
MAX_CHECKED_NAMES = 20_000
#: How long a machine may take for one piece before the transfer counts as broken off.
_PIECE_SECONDS = 120.0
#: What is still read of a refused file, so that its answer reaches a browser that is sending.
_READ_ON_BYTES = 16 * 1024 * 1024


def _fail(status: int, code: str, message: str) -> JSONResponse:
    from openprogram.interfaces.server.websocket_actions.files.reasons import in_reader_language

    return JSONResponse({"ok": False, "code": code, "error_code": code, "error": in_reader_language(message)},
                        status_code=status)


def _exists(path: str) -> JSONResponse:
    return _fail(409, "EXISTS", f"already exists: {path!r}")


def _prepare(project_id: str, path: str, replace: bool = False) -> tuple[str | None, JSONResponse | None]:
    from openprogram.interfaces.server.websocket_actions.files.shared import _resolve, _resolve_entry

    if not path or path.endswith("/") or "\\" in path:
        return None, _fail(400, "INVALID_REQUEST", "path must name a file")
    renamed = renamed_by_windows(path)
    if renamed:
        return None, _fail(400, "INVALID_REQUEST", renamed)
    root, error = _resolve(project_id, "")
    if root is None:
        code = "PROJECT_LOCATION_UNAVAILABLE" if error and "location" in error else "NOT_FOUND"
        return None, _fail(409 if code == "PROJECT_LOCATION_UNAVAILABLE" else 404, code, error or "")
    parent = os.path.dirname(path)
    if parent:
        folder, error = _resolve(project_id, parent)
        if folder is None:
            return None, _fail(403, "INVALID_REQUEST", error or "")
        folder = filesystem_path(folder)
        if os.path.lexists(folder) and not os.path.isdir(folder):
            return None, _fail(409, "EXISTS", f"not a folder: {parent!r}")
        os.makedirs(folder, exist_ok=True)
    target, error = _resolve_entry(project_id, path)
    if target is None:
        return None, _fail(403, "INVALID_REQUEST", error or "")
    target = str(deep_directory(target))  # The staged name beside it can be the longer one.
    if os.path.lexists(target) and (not replace or os.path.isdir(target)):
        return None, _exists(path)
    return target, None


def _discard(staged) -> None:
    with contextlib.suppress(OSError):
        staged.close()
    with contextlib.suppress(OSError):
        os.unlink(staged.name)


def _publish(project_id: str, path: str, staged, target: str, replace: bool = False) -> JSONResponse:
    from openprogram.interfaces.server.websocket_actions.files.shared import _workspace_mutation_lock

    try:
        staged.flush()
        os.fsync(staged.fileno())
        staged.close()
        # A temporary file is its owner's only; an added one reads like any other.
        os.chmod(staged.name, 0o644)
    except OSError as exc:
        return _fail(500, "IO_ERROR", f"{type(exc).__name__}: {exc}")
    with _workspace_mutation_lock(project_id):
        if replace and os.path.lexists(target):
            from openprogram.interfaces.server.websocket_actions.files.mutations import _delete_entry

            if os.path.isdir(target):
                return _exists(path)
            put_away = _delete_entry(project_id, path)
            if not put_away.get("ok"):
                return _fail(500, "IO_ERROR", str(put_away.get("error")))
        try:
            publish_new_file(staged.name, target)
        except FileExistsError:
            return _exists(path)
        except OSError as exc:
            return _fail(500, "IO_ERROR", f"{type(exc).__name__}: {exc}")
        return _arrived(project_id, path)


def _remote():
    """What handles the folders on other machines; the Worker has loaded it by the time a request comes."""
    from openprogram.interfaces.server.websocket_actions.files import remote

    return remote


def _machine_of(project_id: str):
    return _remote().target(project_id)


def _arrived(project_id: str, path: str) -> JSONResponse:
    from openprogram.interfaces.server.websocket_actions.files.metadata import invalidate_cached_sizes

    invalidate_cached_sizes(project_id, [path])
    return JSONResponse({"ok": True, "status": "ready", "project_id": project_id, "path": path})


async def _pieces(request: Request) -> AsyncIterator[bytes]:
    """The request's body, or ``_TooLarge`` past the limit."""
    total = 0
    async for piece in request.stream():
        total += len(piece)
        if total > MAX_UPLOAD_BYTES:
            raise _TooLarge
        if piece:
            yield piece


class _TooLarge(Exception):
    pass


async def _refused(request: Request, answer: JSONResponse) -> JSONResponse:
    left = _READ_ON_BYTES
    # Starlette says with a RuntimeError that the body was read to its end already.
    with contextlib.suppress(RuntimeError, ClientDisconnect):
        async for piece in request.stream():
            left -= len(piece)
            if left < 0:
                break
    return answer


async def _to_machine(request: Request, there, path: str, size: int | None, replace: bool) -> JSONResponse:
    """Hand the file on to the machine that has the project folder."""
    relative, error = _remote().relative(path)
    if error or not relative or path.endswith("/") or "\\" in path:
        return await _refused(request, _fail(400, "INVALID_REQUEST", error or "path must name a file"))
    if size is None:
        # Whether the whole file arrived is told by its size, so one that came without is taken in first.
        whole = await asyncio.to_thread(tempfile.TemporaryFile)
        try:
            size = 0
            async for piece in _pieces(request):
                size += len(piece)
                await asyncio.to_thread(whole.write, piece)
            await asyncio.to_thread(whole.seek, 0)

            async def again() -> AsyncIterator[bytes]:
                while piece := await asyncio.to_thread(whole.read, 1024 * 1024):
                    yield piece

            return await _send(there, relative, size, again(), replace)
        finally:
            await asyncio.shield(asyncio.to_thread(whole.close))
    answer = await _send(there, relative, size, _pieces(request), replace)
    return answer if answer.status_code == 200 else await _refused(request, answer)


async def _send(there, relative: str, size: int, pieces: AsyncIterator[bytes], replace: bool) -> JSONResponse:
    transfer = None
    try:
        transfer = await asyncio.to_thread(_remote().incoming, there, relative, size, replace=replace)
        async for piece in pieces:
            sending = asyncio.ensure_future(asyncio.to_thread(transfer.write, piece))
            done, _ = await asyncio.wait({sending}, timeout=_PIECE_SECONDS)
            if not done:
                raise ConnectionError(f"machine {there.fs.label} took no more of the file for {_PIECE_SECONDS:.0f} seconds")
            if not sending.result():
                break
        arrived, transfer = transfer, None
        await asyncio.to_thread(arrived.finish)
    except FileExistsError:
        return _exists(relative)
    except NotADirectoryError as exc:
        return _fail(409, "EXISTS", f"its folder cannot be made: {exc}")
    except ConnectionError as exc:
        return _fail(502, "MACHINE_UNREACHABLE", str(exc))
    except OSError as exc:
        return _fail(500, "IO_ERROR", str(exc))
    finally:
        if transfer is not None:
            await asyncio.shield(asyncio.to_thread(transfer.cancel))
    return await asyncio.to_thread(_arrived, there.project.id, relative)


def _taken(project_id: str, paths: list[str]) -> set[str]:
    from openprogram.interfaces.server.websocket_actions.files.shared import _resolve_entry

    remote, there = _remote(), _machine_of(project_id)
    if there is not None:
        named = {path: remote.relative(path)[0] for path in paths}
        found = remote.names_taken(there, sorted({name for name in named.values() if name}))
        return {path for path, name in named.items() if name in found}
    taken = set()
    for path in paths:
        target, _error = _resolve_entry(project_id, path)
        if target is not None and os.path.lexists(filesystem_path(target)):
            taken.add(path)
    return taken


async def _receive(request: Request, project_id: str, path: str, replace: bool) -> JSONResponse:
    length = request.headers.get("content-length")
    if length and (not length.isdigit() or int(length) > MAX_UPLOAD_BYTES):
        return _fail(413, "PAYLOAD_TOO_LARGE", "file exceeds the upload limit")
    there = await asyncio.to_thread(_machine_of, project_id)
    if there is not None:
        return await _to_machine(request, there, path, int(length) if length else None, replace)
    target, failure = await asyncio.to_thread(_prepare, project_id, path, replace)
    if failure is not None:
        return await _refused(request, failure)
    staged = await asyncio.to_thread(tempfile.NamedTemporaryFile, prefix=".upload-", dir=os.path.dirname(target), delete=False)
    try:
        async for piece in _pieces(request):
            await asyncio.to_thread(staged.write, piece)
        return await asyncio.to_thread(_publish, project_id, path, staged, target, replace)
    finally:
        await asyncio.shield(asyncio.to_thread(_discard, staged))


def register(app):
    router = APIRouter()

    @router.post("/api/files/upload/check")
    async def check(body: dict):
        project_id, paths = body.get("project_id"), body.get("paths")
        if not isinstance(project_id, str) or not isinstance(paths, list) or len(paths) > MAX_CHECKED_NAMES \
                or not all(isinstance(path, str) and path for path in paths):
            return _fail(400, "INVALID_REQUEST", "project_id and a list of paths are required")
        try:
            taken = await asyncio.to_thread(_taken, project_id, paths)
        except ConnectionError as exc:
            return _fail(502, "MACHINE_UNREACHABLE", str(exc))
        except OSError as exc:
            return _fail(500, "IO_ERROR", str(exc))
        return {"taken": [path for path in paths if path in taken]}

    @router.post("/api/files/upload")
    async def upload(request: Request, project_id: str = "", path: str = "", replace: bool = False):
        try:
            return await _receive(request, project_id, path, replace)
        except _TooLarge:
            return _fail(413, "PAYLOAD_TOO_LARGE", "file exceeds the upload limit")
        except ClientDisconnect:
            return _fail(499, "CANCELLED", "the upload was cancelled")  # Nobody reads it.

    app.include_router(router)
