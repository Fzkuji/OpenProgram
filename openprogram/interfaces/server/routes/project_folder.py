"""What a project's folder brings and what a person repeats in it.

    GET  /api/project-commands     the commands of a folder, each with its last run, and what prepares the folder
    POST /api/project-commands     ``{action: run|stop|question|save|remove|settings, ...}``
    GET  /api/folder-trust         the files that would steer the agent or run something, with their text;
                                   with ``file``, one of them with all of its text
    POST /api/folder-trust         ``{answer: files|always|off|reset, files?: {path: sha256}, declined?: {path: sha256}}``
    GET  /api/chat-folder          ``{commands, trust, previews, secrets}``: in one answer what a window asks about
                                   the folder and the conversation it opens; a part the caller may not read is null

The folder is that of the conversation ``session_id``, with its worktree; of
the project ``project_id`` while the chat was not sent yet; or ``path``, for a
client that was started in a folder. The files of a folder on another machine
count for an outside agent that works there, and are read through the machine's
connection. Both are the owner's: the first starts
commands on this computer, the second decides what may take effect by itself.
Open windows read again on the topics ``project_commands`` and
``folder_trust``; a run ends with a change of ``processes``
(``openprogram.host.project_commands``, ``state.store.project.folder_trust``).
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import said
from openprogram.host._platform import changes
from openprogram.host._platform.language import tr
from openprogram.state.store.project import command_settings, folder_trust

_log = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "no-store"}


class _Refused(Exception):
    """A request that is not carried out: ``code`` is for the page, the message for a person."""

    def __init__(self, status: int, code: str, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.status, self.code, self.detail = status, code, detail


def _unreachable(machine: Any, exc: ConnectionError) -> _Refused:
    return _Refused(503, "unreachable", tr(f"{machine.name} does not answer: {exc}", f"{machine.name} 没有响应：{said(exc)}"), machine.name)


def folder_of(session_id: str = "", project_id: str = "", path: str = "") -> str:
    """The folder a request is about, or ``""`` when it is on another machine or the project has none."""
    from openprogram.state.store.project.project_store import folder_is_here, get_project

    if session_id:
        from openprogram.runtime.context.session_database import default_db

        if default_db().is_created(session_id):
            from openprogram.host.project_commands import folder_in_worktree
            from openprogram.runtime.conversation.session_settings.workdir import (
                remote_project_folder, runtime_location_for,
            )

            if remote_project_folder(session_id):
                return ""
            place = runtime_location_for(session_id, use_context=False)
            tree, project = place["worktree"], place["project"]
            if isinstance(tree, dict):
                return folder_in_worktree(tree["worktree_path"], tree["source_repo"],
                                          project["path"] if isinstance(project, dict) else None)
            return str(place["workdir"] or "")
    if project_id:
        project = get_project(project_id)
        if project is None:
            raise _Refused(404, "not_found", tr("There is no such project.", "没有这个项目。"))
        return str(project.path or "") if folder_is_here(project) else ""
    if path:
        if not os.path.isabs(path) or not os.path.isdir(path):
            raise _Refused(404, "folder_missing", tr(f"The folder {path} does not exist.", f"文件夹 {path} 不存在。"), path)
        return path
    if session_id:
        from openprogram.state.paths import get_default_workdir

        return get_default_workdir()
    raise _Refused(400, "invalid", "session_id, project_id or path is needed")


def machine_of(session_id: str = "", project_id: str = "") -> tuple[Any, str]:
    """``(machine, folder there)`` for a folder that is not on this computer, else ``(None, "")``."""
    from openprogram.host.machines.folder_trust import place_of
    from openprogram.state.store.project.project_store import get_project, project_for_session

    project = None
    if session_id:
        from openprogram.runtime.context.session_database import default_db

        project = project_for_session(session_id) if default_db().is_created(session_id) else None
    return place_of(project or (get_project(project_id) if project_id else None)) or (None, "")


def engine_of(session_id: str, given: str = "") -> str:
    """The provider of the outside agent that answers in the conversation, or ``""`` for OpenProgram's own."""
    from openprogram.runtime.harnesses import is_harness_provider

    if given:
        return given if is_harness_provider(given) else ""
    if not session_id:
        return ""
    from openprogram.runtime.conversation.session_settings.session_model import read_session_chat_model

    provider, _model = read_session_chat_model(session_id)
    return provider if provider and is_harness_provider(provider) else ""


def for_conversation(session_id: str, folder: str, work) -> Any:
    """``work()`` with its processes owned by the conversation, or by the folder while there is none."""
    from openprogram.host.project_commands import folder_owner
    from openprogram.runtime.execution.run_control import as_conversation

    return as_conversation(session_id or folder_owner(folder), work)


def prepare_worktree(session_id: str, folder: str, *, files_of: str = "") -> dict[str, Any] | None:
    """A worktree was just made for a person: the command for new worktrees runs there, when one is set.

    ``files_of`` is the project whose ``.worktreeinclude`` was not applied yet.
    The worktree stays as it is whatever happens here.
    """
    from openprogram.host import project_commands

    try:
        if files_of:
            from openprogram.state.store.project.project_store import get_project
            from openprogram.state.worktree.folder_git import checkout_root
            from openprogram.state.worktree.include_sync import sync_include_files

            source = get_project(files_of)
            root = checkout_root(str(source.path)) if source is not None and source.path else None
            if root:
                sync_include_files(root, folder)
        return for_conversation(session_id, folder, lambda: project_commands.prepare_new(folder))
    except Exception:  # noqa: BLE001 - the worktree is there, and that is what was asked for
        _log.warning("the new worktree %s is not prepared", folder, exc_info=True)
        return None


def _text(body: dict[str, Any], name: str) -> str:
    value = body.get(name)
    return value.strip() if isinstance(value, str) else ""


def _commands_view(folder: str) -> dict[str, Any]:
    from openprogram.host import project_commands

    if not folder:
        return {"folder": "", "worktree": False, "commands": [], "prepare": None, "hidden": []}
    return project_commands.listed(folder)


def _change_commands(body: dict[str, Any]) -> dict[str, Any]:
    from openprogram.host import project_commands

    session_id = _text(body, "session_id")
    folder = folder_of(session_id, _text(body, "project_id"), _text(body, "path"))
    if not folder:
        raise _Refused(409, "other_machine", tr("The commands of a project run on this computer, and this project is on "
                                                "another machine.", "项目的命令在这台电脑上运行，而这个项目在另一台机器上。"))
    action, name = body.get("action"), _text(body, "name")
    answer: dict[str, Any] = {}
    if action == "run":
        answer["run"] = for_conversation(
            session_id, folder, lambda: project_commands.run(folder, name, install=body.get("install") is True))
    elif action == "stop":
        answer["run"] = project_commands.stop(folder, name)
    elif action == "question":
        asked = project_commands.question(folder, name, chinese=body.get("language") == "zh")
        if not asked:
            raise _Refused(404, "not_found", tr("The output of this run is not kept any more. Run the command again.",
                                                "这次运行的输出已不再保留，请重新运行命令。"))
        return {"question": asked}
    elif action == "save":
        command_settings.set_button(folder, body.get("name"), body.get("command"), below=body.get("folder"),
                                    replaces=_text(body, "replaces"))
    elif action == "remove":
        if not name:
            raise ValueError("the name is missing")
        command_settings.remove_button(folder, name)
    elif action == "settings":
        given = {key: body[key] for key in ("prepare", "prepare_new", "hidden") if key in body}
        if not isinstance(given.get("prepare", ""), (str, type(None))) or not isinstance(given.get("hidden", []), list):
            raise ValueError("prepare is a text and hidden a list")
        if "hidden" in given:
            command_settings.set_folder(folder, hidden=given.pop("hidden"))
        if given:
            project_commands.set_preparation(folder, **given)
    else:
        raise ValueError("unknown action")
    return {**_commands_view(folder), **answer}


def _review_of(session_id: str, project_id: str, path: str, engine: str) -> folder_trust.Review | None:
    """The review of the folder a request is about; ``None`` where OpenProgram runs no outside agent."""
    machine, there = machine_of(session_id, project_id)
    if machine is not None:
        from openprogram.host.machines import folder_trust as elsewhere
        from openprogram.runtime.harnesses.machine import METHODS

        if machine.method not in METHODS:
            return None
        try:
            return elsewhere.review(machine, there, engine)
        except ConnectionError as exc:
            raise _unreachable(machine, exc) from exc
    folder = folder_of(session_id, project_id, path)
    return folder_trust.review(folder, engine) if folder else None


def _review(session_id: str, project_id: str, path: str, engine: str, file: str = "") -> dict[str, Any]:
    review = _review_of(session_id, project_id, path, engine_of(session_id, engine))
    if review is None:
        return {"folder": "", "state": "all", "by": "", "pending": [], "agreed": [], "declined": []}
    if not file:
        return review.public()
    found = next((item for item in review.pending if item.path == file), None)
    if found is None:
        raise _Refused(404, "not_found", tr("The file does not wait for a review any more.", "这个文件已不需要审查。"))
    return found.public(whole=True)


def _decide(body: dict[str, Any]) -> dict[str, Any]:
    about = _text(body, "session_id"), _text(body, "project_id"), _text(body, "path")
    files, declined = body.get("files"), body.get("declined")
    for given in (files, declined):
        if given is not None and not (isinstance(given, dict) and all(
                isinstance(key, str) and isinstance(value, str) for key, value in given.items())):
            raise ValueError("files and declined are {path: sha256}")
    machine, there = machine_of(*about[:2])
    if machine is not None:
        from openprogram.host.machines import folder_trust as elsewhere

        try:
            elsewhere.decide(machine, there, _text(body, "answer"), files, declined)
        except ConnectionError as exc:
            raise _unreachable(machine, exc) from exc
    elif folder := folder_of(*about):
        folder_trust.decide(folder, _text(body, "answer"), files, declined)
    else:
        raise _Refused(409, "other_machine", tr("The machine of this folder is not there any more.", "这个文件夹所在的机器已不存在。"))
    return _review(*about, _text(body, "engine"))


_PROJECT_WARM_MARKERS = (
    ".git", ".hg", ".svn", "pyproject.toml", "setup.py", "setup.cfg",
    "package.json", "Cargo.toml", "go.mod", "pom.xml", "build.gradle",
    "build.gradle.kts", "CMakeLists.txt", "Makefile", "composer.json",
    "Gemfile", "Package.swift", "build.zig", "meson.build", "mix.exs",
    "pubspec.yaml", "deno.json", "tsconfig.json",
)


def _warm_opened_project_folder(folder: str) -> None:
    """Trigger non-blocking ``RepoCodeIndex`` and LSP warm-up when opening a real code project."""
    if not folder or not any(os.path.exists(os.path.join(folder, m)) for m in _PROJECT_WARM_MARKERS):
        return
    try:
        from openprogram.state.code_index_warmup import schedule_repo_index_warmup

        schedule_repo_index_warmup(folder)
    except Exception:  # noqa: BLE001 - opening a chat folder must never fail on warmup
        _log.debug("project folder code index auto-warm skipped for %s", folder, exc_info=True)
    try:
        from openprogram.host.lsp import prewarm_workspace

        prewarm_workspace(folder, auto=True)
    except Exception:  # noqa: BLE001 - opening a chat folder must never fail on LSP warmup
        _log.debug("project folder LSP prewarm skipped for %s", folder, exc_info=True)


def _opened(request: Request, session_id: str, project_id: str, engine: str) -> dict[str, Any]:
    """What a window draws beside the message box of a chat, each part as its own address answers it.

    A part is ``None`` when the caller may not read it or it cannot be read; the
    control that needs it asks at its own address, which says why.
    """
    from openprogram.interfaces.server.rbac import require_owner_route
    from openprogram.interfaces.server.routes.execution import web_preview

    def part(scope: str, work) -> Any:
        if require_owner_route(request, scope)[1] is not None:
            return None
        try:
            status, body = _carried_out(work)
        except Exception:  # noqa: BLE001 - the other parts are answered all the same
            _log.warning("a part of what a chat's folder shows was not read", exc_info=True)
            return None
        return body if status == 200 else None

    def secrets() -> Any:
        from openprogram.operations import request_redaction

        return request_redaction.conversation(session_id)

    def commands() -> dict[str, Any]:
        folder = folder_of(session_id, project_id)
        _warm_opened_project_folder(folder)
        return _commands_view(folder)

    return {
        "commands": part("projects:read", commands),
        "trust": part("projects:read", lambda: _review(session_id, project_id, "", engine)),
        "previews": web_preview.shown(request, session_id, project_id) if session_id else None,
        "secrets": part("system:read", secrets) if session_id else None,
    }


def _carried_out(work, *args: Any) -> tuple[int, dict[str, Any]]:
    """The status and the body of the answer; a refusal is ``{"error": sentence, "code": word, "detail"}``."""
    from openprogram.host.web_preview import NotStarted

    try:
        return 200, work(*args)
    except _Refused as exc:
        return exc.status, {"error": str(exc), "code": exc.code, "detail": exc.detail}
    except NotStarted as exc:
        return 409, {"error": said(exc), "code": exc.code, "detail": exc.detail}
    except ValueError as exc:
        return 400, {"error": said(exc), "code": "invalid"}
    except (OSError, RuntimeError) as exc:
        _log.warning("project folder request failed", exc_info=True)
        return 503, {"error": said(exc), "code": "failed"}


def register(app) -> None:
    from openprogram.interfaces.server.rbac import require_owner_route
    from openprogram.interfaces.server.routes.projects import _json_body
    from openprogram.state.paths import get_state_dir

    router = APIRouter()
    for topic, file in ((command_settings.TOPIC, command_settings.FILE), (folder_trust.TOPIC, folder_trust.FILE)):
        changes.publish(topic)
        # The command line writes the same files.
        changes.watch(get_state_dir(), topic, names={file})

    async def answer(work, *args: Any) -> JSONResponse:
        status, body = await asyncio.to_thread(_carried_out, work, *args)
        return JSONResponse(body, status_code=status, headers=_NO_STORE)

    async def change(work, request: Request) -> JSONResponse:
        _, refused = require_owner_route(request, "projects:write")
        if refused is not None:
            return refused
        try:
            body = await _json_body(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc), "code": "invalid"}, status_code=400)
        return await answer(work, body)

    @router.get("/api/project-commands")
    async def get_project_commands(request: Request, session_id: str = "", project_id: str = "", path: str = ""):
        _, refused = require_owner_route(request, "projects:read")
        return refused or await answer(lambda: _commands_view(folder_of(session_id, project_id, path)))

    @router.post("/api/project-commands")
    async def post_project_commands(request: Request):
        return await change(_change_commands, request)

    @router.get("/api/folder-trust")
    async def get_folder_trust(request: Request, session_id: str = "", project_id: str = "", path: str = "",
                               engine: str = "", file: str = ""):
        _, refused = require_owner_route(request, "projects:read")
        return refused or await answer(
            lambda: _review(session_id, project_id, path, engine, file))

    @router.post("/api/folder-trust")
    async def post_folder_trust(request: Request):
        return await change(_decide, request)

    @router.get("/api/chat-folder")
    async def get_chat_folder(request: Request, session_id: str = "", project_id: str = "", engine: str = ""):
        shown = await asyncio.to_thread(_opened, request, session_id, project_id, engine)
        if not any(shown.values()):
            _, refused = require_owner_route(request, "projects:read")
            if refused is not None:
                return refused
        return JSONResponse(shown, headers=_NO_STORE)

    app.include_router(router)


__all__ = ["engine_of", "folder_of", "for_conversation", "prepare_worktree", "register"]
