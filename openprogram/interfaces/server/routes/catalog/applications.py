"""Owner-authenticated application catalog and instance APIs.

The application host (``programs/_host/ui``) is part of the Programs layer,
and importing any of it loads every Program: about 370 modules. Lifespan
startup runs before the server listens, so the service is built, recovered
and its applications loaded in one task, which begins once this start's
first page has its conversations (``server_runtime/first_page.py``), at the
first request that needs an application, or after
``first_page.FALLBACK_SECONDS`` when neither comes. Every request to an
application waits for that task (``_AfterApplicationsLoad``), as it waited
for the load before.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import mimetypes
import re
from urllib.parse import quote
from contextlib import asynccontextmanager

from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse, Response

from openprogram.host import runtime_facts
from openprogram.host._platform.filesystem import register_web_media_types
from openprogram.host._platform.language import said


class _HostModule:
    """A module of the application host, imported on its first use."""

    def __init__(self, name: str) -> None:
        self._name = f"openprogram.programs._host.ui.{name}"

    def __getattr__(self, attribute: str):
        return getattr(importlib.import_module(self._name), attribute)


audio = _HostModule("audio")
catalog = _HostModule("catalog")
loader = _HostModule("loader")
state = _HostModule("state")


# Application windows ship their own scripts, styles and fonts.
register_web_media_types()

logger = logging.getLogger(__name__)


def _report_load_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning("installed applications did not load", exc_info=task.exception())


#: Requests that reach loaded applications wait for the start's load.
_LOADED_PATHS = ("/api/application", "/application-assets/")


class ApplicationsUnavailable(RuntimeError):
    """The application service cannot answer: it has not recovered the last Worker's operations."""

    @classmethod
    def recovery_failed(cls, error: str) -> "ApplicationsUnavailable":
        return cls(f"Applications could not recover the operations left by the last Worker: {error}")


def unavailable_response(exc: ApplicationsUnavailable) -> JSONResponse:
    return JSONResponse({"error": "applications_unavailable", "message": str(exc)}, status_code=503)


async def _recovered(loading: dict) -> None:
    """Wait until the service has recovered; raise when its latest attempt failed.

    A request that finds the last attempt failed asks for another one at once
    and answers with that attempt's outcome.
    """
    if loading.get("recovered"):
        return
    loading["wanted"].set()
    error = await asyncio.shield(loading["outcome"])
    if error is not None:
        raise ApplicationsUnavailable.recovery_failed(error)


class _AfterApplicationsLoad:
    """Hold application requests until the start's load has finished.

    Until the service has recovered they get a 503 naming why, never an
    answer from a service whose operations were not recovered.
    """

    def __init__(self, app, loading: dict):
        self.app = app
        self.loading = loading

    async def __call__(self, scope, receive, send):
        task = self.loading.get("task")
        if (task is not None and scope["type"] in ("http", "websocket")
                and scope.get("path", "").startswith(_LOADED_PATHS)
                and not (task.done() and self.loading.get("recovered"))):
            try:
                if task.done() and not self.loading.get("recovered"):
                    raise ApplicationsUnavailable("Applications are unavailable: the Worker is stopping")
                await _recovered(self.loading)
            except ApplicationsUnavailable as exc:
                if scope["type"] == "http":
                    await unavailable_response(exc)(scope, receive, send)
                else:
                    await send({"type": "websocket.close", "code": 1013, "reason": "applications unavailable"})
                return
            except asyncio.CancelledError:
                raise
            if not task.done():
                with contextlib.suppress(Exception):
                    await asyncio.shield(task)
        await self.app(scope, receive, send)


CSP = "sandbox allow-scripts; default-src 'none'; script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'none'; frame-src 'none'; form-action 'none'; base-uri 'none'"


def _build_service():
    """The application service, and the catalog watched for the CLI's changes."""
    from openprogram.host._platform import changes
    # First, so this thread's import and a request's cannot wait for each other.
    runtime_facts.load_programs()
    from openprogram.programs._host.ui.service import ApplicationService

    service = ApplicationService()
    # The CLI installs, enables and removes applications by writing the
    # catalog; open Launchpads hear of it from the file.
    catalog_file = catalog.catalog_store.path()
    changes.watch(catalog_file.parent, "applications", names={catalog_file.name})
    return service


async def _until_needed(wanted: asyncio.Event) -> None:
    """Until the first page has its conversations or an application is asked for."""
    from openprogram.host._platform import changes
    from openprogram.interfaces.server.server_runtime import first_page

    # Start as soon as the list arrives. Polling here lets the socket's
    # function list or the first conversation load all the Programs first.
    loop = asyncio.get_running_loop()
    unsubscribe = changes.subscribe(first_page.SERVED_TOPIC, lambda _: loop.call_soon_threadsafe(wanted.set))
    try:
        if not first_page.served():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(wanted.wait(), timeout=first_page.FALLBACK_SECONDS)
    finally:
        unsubscribe()


async def ready_service(app):
    """``app``'s application service, once built and recovered.

    Raises :class:`ApplicationsUnavailable` while recovery fails.
    """
    await _recovered(app.state.applications_loading)
    return app.state.applications


#: Seconds before recovering again after a failed attempt: the first wait, and the longest.
RECOVERY_RETRY_SECONDS = (2.0, 60.0)


def register(app):
    service = None
    loading: dict = {}
    app.add_middleware(_AfterApplicationsLoad, loading=loading)
    previous_lifespan = app.router.lifespan_context

    async def start(wanted: asyncio.Event) -> None:
        nonlocal service
        await _until_needed(wanted)
        backoff = RECOVERY_RETRY_SECONDS[0]
        while True:
            wanted.clear()
            try:
                if service is None:
                    service = await asyncio.to_thread(_build_service)
                    app.state.applications = service
                await asyncio.to_thread(service.recover)
                error = None
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                logger.exception("application operations left by the last Worker were not recovered")
            outcome, loading["outcome"] = loading["outcome"], asyncio.get_running_loop().create_future()
            if error is None:
                loading["recovered"] = True
            outcome.set_result(error)
            if error is None:
                break
            # Again after a while, or as soon as an application is asked for.
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(wanted.wait(), timeout=backoff)
            backoff = min(backoff * 2, RECOVERY_RETRY_SECONDS[1])
        # Recordings hand their chunks to operations through this service.
        audio.attach(service, asyncio.get_running_loop())
        # Installed applications load in the worker, from their sources,
        # while the server already answers: loading digests every file
        # of every application, and each one that loads tells open
        # Launchpads and pages through the "applications" topic.
        await asyncio.to_thread(loader.sync)

    @asynccontextmanager
    async def lifespan(current):
        async with previous_lifespan(current) as value:
            loading.clear()
            loading["wanted"] = asyncio.Event()
            # The outcome of the recovery attempt in progress or next: None,
            # or why it failed.
            loading["outcome"] = asyncio.get_running_loop().create_future()
            app.state.applications_loading = loading
            loading["task"] = asyncio.create_task(start(loading["wanted"]))
            loading["task"].add_done_callback(_report_load_failure)
            try:
                yield value
            finally:
                task = loading.pop("task")
                if not loading.get("recovered"):
                    task.cancel()  # not needed yet, or waiting to recover again: nothing to finish
                with contextlib.suppress(BaseException):
                    await task
                if service is not None:
                    await asyncio.to_thread(audio.stop_all)
                    audio.detach()
                    await service.close()
                    await asyncio.to_thread(loader.unload_all)
    app.router.lifespan_context = lifespan

    async def guarded(action):
        try:
            value = await action()
            return JSONResponse(value)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValueError, TypeError, KeyError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:
            from jsonschema.exceptions import ValidationError, SchemaError
            if isinstance(exc, (ValidationError, SchemaError)):
                return JSONResponse({"error": exc.message}, status_code=400)
            raise

    @app.get("/api/applications")
    def listing():
        from openprogram.programs._host.registry import builtin_application_states
        return {"applications": catalog.installed(), "builtin": builtin_application_states()}

    @app.post("/api/applications/install")
    async def install(body: dict):
        async def apply():
            async with service.lock:
                result = await asyncio.to_thread(catalog.install, body["path"], replace=body.get("replace", False), trust=body.get("trust", False))
                if await asyncio.to_thread(loader.reload, result["id"]) is None:
                    raise ValueError(loader.error(result["id"]) or "application did not load")
                return result
        return await guarded(apply)

    @app.patch("/api/applications/{app_id}")
    async def configure(app_id: str, body: dict):
        async def apply():
            async with service.lock:
                if body.get("enabled") is False:
                    await service.revoke(app_id)
                result = catalog.configure(app_id, **body)
                # Disable disposes the application's context; enable loads it.
                if "enabled" in body or "display_title" in body:
                    await asyncio.to_thread(loader.reload, app_id)
                return result
        return await guarded(apply)

    @app.delete("/api/applications/{app_id}")
    async def remove(app_id: str):
        async def apply():
            async with service.lock:
                await service.revoke(app_id)
                catalog.remove(app_id)
                await asyncio.to_thread(loader.unload, app_id)
                return {"ok": True}
        return await guarded(apply)

    # Software of its own (programs/_host/ui/export.py): the window
    # writes it into a folder the owner chose and may then show it there.
    exported: set[str] = set()

    @app.post("/api/applications/{app_id}/export")
    async def export_application(app_id: str, body: dict):
        async def apply():
            import sys
            from pathlib import Path
            from openprogram.programs._host.ui.export import export
            folder = str(body.get("output") or "").strip() or "~/Downloads"

            def _ensure_folder() -> None:
                expanded_folder = Path(folder).expanduser()
                if sys.platform == "darwin" and folder in ("~/Applications", str(Path.home() / "Applications")):
                    expanded_folder.mkdir(parents=True, exist_ok=True)
                if not expanded_folder.is_dir():
                    raise ValueError(f"{folder} is not a folder")

            await asyncio.to_thread(_ensure_folder)
            # The page draws the application's icon and sends it as a PNG data URL.
            icon = None
            drawn = str(body.get("icon") or "")
            if drawn.startswith("data:image/png;base64,"):
                import base64
                import binascii
                try:
                    icon = base64.b64decode(drawn.split(",", 1)[1], validate=True)
                except binascii.Error:
                    raise ValueError("the icon is not a PNG") from None
            try:
                result = await asyncio.to_thread(
                    export, app_id, Path(folder), format="app" if sys.platform == "darwin" else "dir",
                    next_free=True, icon=icon)
            except (PermissionError, FileExistsError) as exc:  # the folder chosen: say so beside the form
                raise ValueError(str(exc)) from None
            exported.add(result["path"])
            return result
        return await guarded(apply)

    @app.post("/api/applications/exports/reveal")
    async def reveal_export(body: dict):
        """Show an export this worker wrote in the file manager; no other path."""
        def reveal(path: str):
            from openprogram.interfaces.server.websocket_actions.files.mutations import reveal_in_file_manager
            from openprogram.interfaces.server.websocket_actions.files.reasons import in_reader_language
            result = reveal_in_file_manager(path)
            if result.get("error"):
                raise ValueError(in_reader_language(result["error"]))
            return {"ok": True}

        async def apply():
            path = str(body.get("path") or "")
            if path not in exported:
                raise FileNotFoundError("not an export of this session")
            return await asyncio.to_thread(reveal, path)
        return await guarded(apply)

    @app.post("/api/applications/exports/open")
    async def open_export(body: dict):
        """Launch an export this worker wrote; no other path."""
        async def apply():
            from openprogram.host._platform import file_manager
            path = str(body.get("path") or "")
            if path not in exported:
                raise FileNotFoundError("not an export of this session")
            try:
                await asyncio.to_thread(file_manager.open_application, path)
            except file_manager.NoFileManager as exc:
                raise ValueError(said(exc)) from None
            except OSError as exc:
                raise ValueError(f"{type(exc).__name__}: {said(exc)}") from None
            return {"ok": True}
        return await guarded(apply)

    def ui_url(key, definition):
        return f"/application-assets/{key}/{definition['digest']}/{state.asset_token(key, definition['digest'])}/{quote(definition['ui']['entry'], safe='/')}"

    @app.get("/api/applications/{app_id}/launch-context")
    async def launch_context(app_id: str):
        async def apply():
            catalog.get(app_id)
            from pathlib import Path
            from openprogram.runtime.permissions.authority import owner_principal_id
            from openprogram.state.store.project import list_projects
            from openprogram.state.store.project.project_store import folder_is_here
            # An application runs on this computer: only folders here can be its project.
            projects = [{"id": p.id, "name": p.name, "path": p.path} for p in list_projects()
                        if p.path and not p.hidden and folder_is_here(p) and Path(p.path).is_dir()]  # noqa: ASYNC240 - one stat per project folder
            valid = {p["id"] for p in projects}
            with state.connect() as db:
                bindings = [r[0] for r in db.execute("SELECT project_id FROM instances WHERE app_id=? AND owner=? ORDER BY rowid DESC",
                                                    (app_id, owner_principal_id())) if r[0] in valid]
            return {"projects": projects, "bindings": bindings}
        return await guarded(apply)

    @app.post("/api/applications/{app_id}/open")
    async def open_application(app_id: str, body: dict):
        """Open an instance; with ``session_id`` the window belongs to that chat.

        While a session holds a window of the application, the session's
        deferred-tool catalog says it is open and how to load its entries;
        opening it loads nothing (deferred-tools.html).
        """
        async def apply():
            definition = catalog.get(app_id)
            instance = state.instance(definition, body.get("project_id", ""))
            if body.get("session_id"):
                from openprogram.programs._host.ui.bindings import bind
                bind(str(body["session_id"]), instance["id"])
            return {"instance_id": instance["id"], "application": definition,
                    "ui_url": ui_url(instance["id"], definition)}
        return await guarded(apply)

    @app.post("/api/applications/{app_id}/close")
    async def close_application(app_id: str, body: dict):
        """The window of ``instance_id`` in ``session_id`` closed."""
        async def apply():
            from openprogram.programs._host.ui.bindings import release
            instance = state.get_instance(str(body["instance_id"]))
            if instance["app_id"] != app_id:
                raise ValueError("instance belongs to another application")
            release(str(body["session_id"]), instance["id"])
            return {"ok": True}
        return await guarded(apply)

    @app.get("/api/application-instances/{key}")
    async def instance_info(key: str):
        async def apply():
            instance = state.get_instance(key)
            definition = catalog.get(instance["app_id"])
            with state.connect() as db:
                ids = [r[0] for r in db.execute("SELECT id FROM operations WHERE instance_id=? ORDER BY rowid DESC LIMIT 100", (key,))]
            # A window is opening: its first operations should not wait for Python.
            service.prepare_soon(definition)
            return {"instance": instance, "application": definition, "ui_url": ui_url(key, definition), "runs": [service.describe(i) for i in ids]}
        return await guarded(apply)

    @app.post("/api/application-instances/{key}/operations/{operation}")
    async def invoke(key: str, operation: str, body: dict):
        async def apply():
            current = catalog.get(state.get_instance(key)["app_id"])
            if body.get("digest") != current["digest"]:
                raise ValueError("application was updated; reopen before starting a new operation")
            return await service.submit(key, operation, body.get("input", {}), body.get("request_key", ""), agent=body.get("agent", False))
        return await guarded(apply)

    @app.get("/api/application-instances/{key}/state")
    async def load_state(key: str):
        async def apply():
            definition = catalog.get(state.get_instance(key)["app_id"])
            if "storage.app" not in definition["capabilities"]:
                raise ValueError("application does not declare storage.app")
            return state.data(key)
        return await guarded(apply)

    @app.put("/api/application-instances/{key}/state")
    async def save_state(key: str, body: dict):
        async def apply():
            definition = catalog.get(state.get_instance(key)["app_id"])
            if "storage.app" not in definition["capabilities"] or type(body.get("version")) is not int:
                raise ValueError("storage capability and expected version required")
            return state.data(key, body.get("value"), expected_version=body["version"])
        return await guarded(apply)

    @app.post("/api/application-instances/{key}/conversations")
    async def conversation(key: str, body: dict):
        """The conversation the window keeps under ``body.key``, working in
        ``body.folder`` (``state.conversation``)."""
        return await guarded(lambda: asyncio.to_thread(
            state.conversation, key, body.get("key"), body.get("folder") or ""))

    @app.post("/api/application-instances/{key}/conversations/{session_id}/show")
    async def show_conversation(key: str, session_id: str):
        """Whether the window may show ``session_id``: only a conversation its backend opened."""
        async def apply():
            definition = catalog.get(state.get_instance(key)["app_id"])
            if "conversation" not in definition["capabilities"]:
                raise ValueError("application does not declare conversation")
            if not state.started_conversation(key, session_id):
                raise FileNotFoundError("the application did not open this conversation")
            return {"session_id": session_id}
        return await guarded(apply)

    # Recordings (capability audio.record): the host records, the application's operations take the chunks.
    @app.get("/api/application-instances/{key}/audio")
    async def audio_status(key: str):
        async def apply():
            return {"recording": await asyncio.to_thread(audio.status, key), "system_audio": audio.support()}
        return await guarded(apply)

    @app.get("/api/application-instances/{key}/audio/programs")
    async def audio_programs(key: str):
        """The programs whose sound a recording can take alone (Windows)."""
        def read():
            audio.status(key)  # the application must declare audio.record
            return audio.programs()
        return await guarded(lambda: asyncio.to_thread(read))

    @app.post("/api/application-instances/{key}/audio")
    async def audio_start(key: str, body: dict):
        """Start recording. ``microphone_format`` is the form the page uploads the microphone in: ``wav`` where
        this computer has no ffmpeg to convert the browser's own format, else ``webm``. ``program`` takes one
        program's sound instead of the computer's."""
        def begin():
            from openprogram.runtime import speech_link
            started = audio.start(key, body.get("key"), tracks=body.get("tracks") or audio.TRACKS,
                                  max_seconds=body.get("max_seconds") or audio.MAX_SECONDS,
                                  program=body.get("program") or "")
            return {**started, "microphone_format": "webm" if speech_link.readiness()["ffmpeg"] else "wav"}
        return await guarded(lambda: asyncio.to_thread(begin))

    @app.post("/api/application-instances/{key}/audio/{recording_id}/chunks")
    async def audio_chunk(key: str, recording_id: str, request: Request):
        async def apply():
            params = request.query_params
            try:
                seq = int(params.get("seq", ""))
                t_ms = int(float(params.get("t_ms", "")))
            except ValueError:
                raise ValueError("seq and t_ms must be numbers") from None
            content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
            suffix = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "mp4",
                      "audio/wav": "wav", "audio/x-wav": "wav"}.get(content_type, "webm")
            data = await request.body()
            return await asyncio.to_thread(audio.take, key, recording_id, params.get("track", ""), seq, t_ms,
                                           data, suffix)
        return await guarded(apply)

    @app.post("/api/application-instances/{key}/audio/{recording_id}/stop")
    async def audio_stop(key: str, recording_id: str):
        return await guarded(lambda: asyncio.to_thread(audio.stop, key, recording_id, "done"))

    @app.get("/api/application-runs/{run_id}")
    async def run(run_id: str, after: int = 0):
        def _load():
            info = service.describe(run_id)
            with state.connect() as db:
                rows = db.execute("SELECT sequence,payload FROM events WHERE run_id=? AND sequence>? ORDER BY sequence LIMIT 200", (run_id, after)).fetchall()
            return {**info, "events": [{"sequence": r[0], **json.loads(r[1])} for r in rows]}
        return await guarded(lambda: asyncio.to_thread(_load))

    @app.post("/api/application-runs/{run_id}/cancel")
    async def cancel(run_id: str):
        return await guarded(lambda: service.cancel(run_id))

    @app.post("/api/application-runs/{run_id}/answer")
    async def answer(run_id: str, body: dict):
        return await guarded(lambda: service.answer(run_id, body.get("request_id", ""), body.get("answer")))

    @app.get("/application-assets/{key}/{digest}/{token}/{relative:path}")
    async def resource(key: str, digest: str, token: str, relative: str, request: Request):
        try:
            definition = state.asset_definition(key, digest, token)
            if digest != definition["digest"]:
                raise FileNotFoundError("application version changed; reopen application")
            # The UI is served from the application's own directory while
            # its context keeps it loaded under this digest.
            from pathlib import Path
            root = catalog.contained(Path(definition["path"]), definition["ui"]["root"])
            target = catalog.contained(root, relative)
            if not target.is_file():
                raise FileNotFoundError("application asset not found")
            asset_base = str(request.base_url).rstrip('/') + f"/application-assets/{key}/{digest}/{token}/"
            # The frame's origin is opaque (sandbox), and WebKit reads 'self'
            # there as that opaque origin, refusing the application's own
            # scripts: name the application's folder and the host as well.
            origin = str(request.base_url).rstrip('/')
            policy = CSP.replace("connect-src 'none'", "connect-src " + asset_base) \
                .replace("'self'", "'self' " + asset_base) + "; frame-ancestors 'self' " + origin
            headers = {"Access-Control-Allow-Origin": "*", "Content-Security-Policy": policy, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}
            if target.suffix.lower() == ".html":
                sdk = (Path(__file__).parent.parent / "application-sdk.js").read_text(encoding="utf-8")
                html = target.read_text(encoding="utf-8")
                bootstrap = "<script>" + sdk + "</script>"
                doctype = re.match(r"\s*<!doctype[^>]*>", html, re.IGNORECASE)
                offset = doctype.end() if doctype else 0
                return Response(html[:offset] + bootstrap + html[offset:], media_type="text/html", headers=headers)
            return FileResponse(target, media_type=mimetypes.guess_type(target.name)[0] or "application/octet-stream", headers=headers)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
