"""Project logo capability, serving, and AI generation HTTP routes."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
import json
import math
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from openprogram.host._platform.language import tr
from openprogram.operations.project_logo import (
    ProjectLogoError,
    auto_generate_enabled,
    available_image_models,
    default_image_model,
    generate_missing_project_logos,
    generate_project_logo,
    generating_project_ids,
    logo_capabilities_summary,
)
from openprogram.operations import project_logo as _project_logo_mod
from openprogram.runtime.conversation.peer_agents.team_coordinator import (
    TeamMember,
    team_coordinator_for_project,
)
from openprogram.state.store.project import project_store
from openprogram.state.store.project.work_board import work_board_for_project


def _require_project_owner(
    request: Request,
    *,
    scope: str = "projects:write",
    project_id: str | None = None,
    workspace_id: str | None = None,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    from openprogram.interfaces.server.rbac import (
        authorize_route_actor,
        resolve_project_workspace_id,
    )

    if workspace_id is not None:
        eff_ws = str(workspace_id or "").strip() or "default"
    else:
        eff_ws = resolve_project_workspace_id(project_id) if project_id is not None else None
    actor, _, err_code = authorize_route_actor(request, scope, workspace_id=eff_ws)
    if err_code == 401:
        return None, JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    if err_code == 403 or actor is None:
        return None, JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    return actor, None


async def _json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"invalid JSON body: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("request body must be a JSON object")
    return parsed


class ProjectRenameRequest(BaseModel):
    name: str


class WorkBoardItemCreateRequest(BaseModel):
    title: str
    description: str = ""
    priority: int = 0
    parent_id: str | None = None
    required_skills: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class WorkBoardClaimRequest(BaseModel):
    owner_id: str
    lease_seconds: float = 300.0


class WorkBoardTransitionRequest(BaseModel):
    status: str
    owner_id: str | None = None
    expected_owner_id: str | None = None
    note: str = ""
    output: Any = None
    lease_seconds: float | None = None


class TeamMemberRegisterRequest(BaseModel):
    member_id: str
    role: str = "agent"
    skills: list[str] = Field(default_factory=list)
    max_concurrent: int = 1


class TeamAssignRequest(BaseModel):
    member_id: str
    lease_seconds: float = 300.0


class TeamHandoffRequest(BaseModel):
    item_id: str
    from_member_id: str
    to_member_id: str
    note: str = ""
    lease_seconds: float = 300.0


class TeamMessageCreateRequest(BaseModel):
    sender_id: str
    body: str
    recipient_id: str | None = None
    kind: str = "note"


class WorkspacePurgeRequest(BaseModel):
    delete_sessions: bool = True
    anonymize_audit: bool = True
    dry_run: bool = False


def _openapi_body(model_cls: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model_cls.model_json_schema()}},
        }
    }


def register(app) -> None:
    router = APIRouter()

    @router.get("/api/projects/logo-capabilities")
    async def get_logo_capabilities(request: Request):
        _, auth_err = _require_project_owner(request, scope="projects:read")
        if auth_err is not None:
            return auth_err
        if (
            available_image_models is _project_logo_mod.available_image_models
            and default_image_model is _project_logo_mod.default_image_model
            and auto_generate_enabled is _project_logo_mod.auto_generate_enabled
            and generating_project_ids is _project_logo_mod.generating_project_ids
        ):
            content = await asyncio.to_thread(logo_capabilities_summary)
        else:
            models = await asyncio.to_thread(available_image_models)
            default_model = await asyncio.to_thread(default_image_model)
            content = {
                "available": bool(default_model),
                "default_model": default_model,
                "models": models,
                "auto_generate": await asyncio.to_thread(auto_generate_enabled),
                "generating": generating_project_ids(),
            }
        return JSONResponse(
            content=content,
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/api/projects/logos/generate-all")
    async def post_generate_all_logos(request: Request):
        actor, auth_err = _require_project_owner(request, scope="projects:write")
        if auth_err is not None:
            return auth_err
        from openprogram.state.authority import is_scoped_principal

        if is_scoped_principal(actor) and "*" not in (actor.get("scopes") or ()):
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
        try:
            body = await _json_body(request)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        model = body.get("model")
        if model is not None and not isinstance(model, str):
            return JSONResponse({"ok": False, "error": "model must be a string"}, status_code=400)
        overwrite = body.get("overwrite", False)
        if not isinstance(overwrite, bool):
            return JSONResponse({"ok": False, "error": "overwrite must be a boolean"}, status_code=400)

        from openprogram.interfaces.server.websocket_actions.project import _projects_changed

        try:
            summary = await generate_missing_project_logos(
                model=model,
                overwrite=overwrite,
                on_project_done=_projects_changed,
            )
            return JSONResponse(summary)
        except ProjectLogoError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc), "code": exc.code},
                status_code=exc.status_code,
            )

    @router.get("/api/projects/{project_id}/logo")
    async def get_project_logo(project_id: str, request: Request):
        _, auth_err = _require_project_owner(request, scope="projects:read", project_id=project_id)
        if auth_err is not None:
            return auth_err
        found = await asyncio.to_thread(project_store.read_project_logo, project_id)
        if found is None:
            return JSONResponse({"error": "project logo not found"}, status_code=404)
        data, mime, version = found
        # The owner middleware makes every protected response no-store; the
        # ?v= the page adds still names each version apart.
        return Response(
            content=data,
            media_type=mime,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox",
                "ETag": f'"{version}"',
            },
        )

    @router.post("/api/projects/{project_id}/logo/generate")
    async def post_generate_project_logo(project_id: str, request: Request):
        _, auth_err = _require_project_owner(request, scope="projects:write", project_id=project_id)
        if auth_err is not None:
            return auth_err
        try:
            body = await _json_body(request)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        model = body.get("model")
        hint = body.get("hint")
        if model is not None and not isinstance(model, str):
            return JSONResponse({"ok": False, "error": "model must be a string"}, status_code=400)
        if hint is not None and not isinstance(hint, str):
            return JSONResponse({"ok": False, "error": "hint must be a string"}, status_code=400)

        from openprogram.interfaces.server.websocket_actions.project import (
            _projects_changed,
            project_row,
        )

        try:
            result = await generate_project_logo(
                project_id,
                model=model,
                hint=(hint or "")[:240],
            )
        except ProjectLogoError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc), "code": exc.code},
                status_code=exc.status_code,
            )

        _projects_changed(project_id)
        updated = await asyncio.to_thread(project_store.get_project, project_id)
        payload = {**result}
        if updated is not None:
            payload["project"] = await project_row(updated)
        return JSONResponse(payload)

    @router.post("/api/projects/{project_id}/rename", openapi_extra=_openapi_body(ProjectRenameRequest))
    async def rename_project_route(project_id: str, request: Request):
        _, auth_err = _require_project_owner(request, scope="projects:write", project_id=project_id)
        if auth_err is not None:
            return auth_err

        try:
            body = await _json_body(request)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        def _do_rename() -> tuple[int, dict[str, Any]]:
            from openprogram.interfaces.server.websocket_actions.project import (
                _projects_changed,
                _project_dict,
                _latest_session_times,
                _project_updated_at,
            )
            from openprogram.interfaces.server.websocket_actions.session.listing import list_counts
            from openprogram.runtime.context.session_database import default_db

            try:
                updated = project_store.rename_project(project_id, body.get("name"))
            except ValueError as exc:
                msg = str(exc)
                status_code = 404 if msg == tr("unknown project", "没有这个项目") else 400
                return status_code, {"ok": False, "error": msg}

            _projects_changed(project_id)
            try:
                latest = _latest_session_times(default_db().catalog)
            except Exception:
                latest = {}
            row = _project_dict(
                updated,
                project_store.conversation_ids(updated.id),
                project_store.same_as_by_project(),
                list_counts()["projects"],
                updated_at=_project_updated_at(updated, latest),
            )
            return 200, {"ok": True, "project": row}

        status_code, payload = await asyncio.to_thread(_do_rename)
        return JSONResponse(payload, status_code=status_code)

    @router.delete("/api/projects/{project_id}/logo")
    async def delete_project_logo(project_id: str, request: Request):
        _, auth_err = _require_project_owner(request, scope="projects:write", project_id=project_id)
        if auth_err is not None:
            return auth_err
        from openprogram.interfaces.server.websocket_actions.project import (
            _projects_changed,
            project_row,
        )

        try:
            updated = await asyncio.to_thread(project_store.clear_project_logo, project_id)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)

        _projects_changed(project_id)
        return JSONResponse({"ok": True, "project": await project_row(updated)})

    def _emit_board(project_id: str, action: str, data: dict[str, Any]) -> None:
        from openprogram.runtime.events import emit_ws_frame

        emit_ws_frame({
            "type": "work_board_updated",
            "project_id": project_id,
            "action": action,
            **data,
        })
        from openprogram.programs.tools.planning.work_board import tasks

        tasks.changed(project_id)

    def _validate_str_list(value: Any, field_name: str) -> tuple[str, ...]:
        if value is None:
            return ()
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"{field_name} must be a list of strings")
        out: list[str] = []
        for entry in value:
            if not isinstance(entry, str) or not entry.strip():
                raise ValueError(f"{field_name} entries must be non-empty strings")
            cleaned = entry.strip()
            if cleaned not in out:
                out.append(cleaned)
        return tuple(out)

    def _validate_int_field(
        value: Any,
        field_name: str,
        *,
        default: int,
        minimum: int | None = None,
    ) -> int:
        if value is None:
            return default
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{field_name} must be an integer")
        if minimum is not None and value < minimum:
            raise ValueError(f"{field_name} must be >= {minimum}")
        return value

    def _validate_positive_float(
        value: Any,
        field_name: str,
        *,
        default: float,
    ) -> float:
        if value is None:
            return default
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{field_name} must be a positive number")
        num = float(value)
        if not math.isfinite(num) or num <= 0:
            raise ValueError(f"{field_name} must be a finite positive number")
        return num

    def _wb_deps() -> dict[str, Any]:
        import os
        import posixpath
        from openprogram.host.resources import workbench_files
        from openprogram.interfaces.server.websocket_actions.files import remote as _remote
        from openprogram.interfaces.server.websocket_actions.files.mutations import (
            _copy_entry,
            _delete_entry,
            _rename_entry,
        )
        from openprogram.interfaces.server.websocket_actions.files.query import _project_info
        return {
            "os": os,
            "posixpath": posixpath,
            "wf": workbench_files,
            "remote": _remote,
            "rename_entry": _rename_entry,
            "copy_entry": _copy_entry,
            "delete_entry": _delete_entry,
            "project_info": _project_info,
        }

    @router.get("/api/projects/{project_id}/workbenches")
    async def get_project_workbenches(project_id: str, request: Request):
        """The project's workbenches (.canvas files), newest first."""
        _, auth_err = _require_project_owner(request, scope="projects:read", project_id=project_id)
        if auth_err is not None:
            return auth_err
        deps = await asyncio.to_thread(_wb_deps)
        if deps["remote"].target(project_id) is not None:
            return JSONResponse({"project_id": project_id, "items": [], "truncated": False, "remote": True},
                                headers={"Cache-Control": "no-store"})
        root, _name, error = await asyncio.to_thread(deps["project_info"], project_id)
        if error or not root:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        result = await asyncio.to_thread(deps["wf"].find_workbenches, root)
        return JSONResponse({"project_id": project_id, **result}, headers={"Cache-Control": "no-store"})

    def _refusal_response(error: Any) -> JSONResponse:
        code = getattr(error, "code", None) or "INVALID_REQUEST"
        message = str(error)
        status = 404 if code == "NOT_FOUND" else 409 if code == "CONFLICT" else 400
        return JSONResponse({"ok": False, "error": message, "code": code}, status_code=status)

    def _notify_workbench_paths(root: str | None, *rel_paths: str) -> None:
        if not root:
            return
        try:
            import os
            from openprogram.host import file_changes
            abs_paths = [os.path.join(root, *p.split("/")) for p in rel_paths if p]
            if abs_paths:
                file_changes.written(*abs_paths, new_folders=True)
        except Exception:
            import logging
            logging.getLogger(__name__).debug("failed to notify workbench paths %s", rel_paths, exc_info=True)

    @router.post("/api/projects/{project_id}/workbenches/rename")
    async def rename_project_workbench(project_id: str, request: Request):
        """Rename a `.canvas` workbench within its folder."""
        _, auth_err = _require_project_owner(request, scope="projects:write", project_id=project_id)
        if auth_err is not None:
            return auth_err
        deps = await asyncio.to_thread(_wb_deps)
        posixpath = deps["posixpath"]
        wf = deps["wf"]

        try:
            body = await _json_body(request)
            src_rel = wf.validate_workbench_rel_path(str(body.get("path") or ""))
            typed_name = str(body.get("name") or "").strip()
            if not typed_name:
                raise ValueError("new workbench name is required")
            folder = posixpath.dirname(src_rel)
            filename = wf.workbench_file_name(typed_name)
            dst_rel = f"{folder}/{filename}" if folder else filename
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc), "code": "INVALID_REQUEST"}, status_code=400)

        if src_rel == dst_rel:
            return JSONResponse({"ok": True, "path": dst_rel, "name": dst_rel.rsplit("/", 1)[-1][:-len(".canvas")]})

        result = await asyncio.to_thread(deps["rename_entry"], project_id, src_rel, dst_rel)
        if result.get("error"):
            return _refusal_response(result["error"])
        if deps["remote"].target(project_id) is None:
            root, _name, _err = await asyncio.to_thread(deps["project_info"], project_id)
            _notify_workbench_paths(root, src_rel, dst_rel)
        return JSONResponse({"ok": True, "old_path": src_rel, "path": dst_rel,
                             "name": dst_rel.rsplit("/", 1)[-1][:-len(".canvas")]})

    @router.post("/api/projects/{project_id}/workbenches/duplicate")
    async def duplicate_project_workbench(project_id: str, request: Request):
        """Duplicate a `.canvas` workbench into a free sibling file."""
        _, auth_err = _require_project_owner(request, scope="projects:write", project_id=project_id)
        if auth_err is not None:
            return auth_err
        deps = await asyncio.to_thread(_wb_deps)
        posixpath = deps["posixpath"]
        wf = deps["wf"]

        try:
            body = await _json_body(request)
            src_rel = wf.validate_workbench_rel_path(str(body.get("path") or ""))
            requested_name = str(body.get("name") or "").strip()
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc), "code": "INVALID_REQUEST"}, status_code=400)

        folder, src_name = posixpath.split(src_rel)
        stem = src_name[:-len(".canvas")]
        target_name = wf.workbench_file_name(requested_name) if requested_name else wf.workbench_file_name(f"{stem} copy")
        desired_rel = f"{folder}/{target_name}" if folder else target_name

        if deps["remote"].target(project_id) is None:
            root, _name, error = await asyncio.to_thread(deps["project_info"], project_id)
            if error or not root:
                return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
            try:
                dst_rel = await asyncio.to_thread(wf.free_workbench_rel_path, root, desired_rel)
            except (ValueError, FileExistsError) as exc:
                return JSONResponse({"ok": False, "error": str(exc), "code": "CONFLICT"}, status_code=409)
        else:
            root = None
            dst_rel = desired_rel

        result = await asyncio.to_thread(deps["copy_entry"], project_id, src_rel, dst_rel)
        if result.get("error"):
            return _refusal_response(result["error"])
        _notify_workbench_paths(root, dst_rel)
        return JSONResponse({"ok": True, "source_path": src_rel, "path": dst_rel,
                             "name": dst_rel.rsplit("/", 1)[-1][:-len(".canvas")]})

    @router.post("/api/projects/{project_id}/workbenches/delete")
    async def delete_project_workbench(project_id: str, request: Request):
        """Move a `.canvas` workbench to OpenProgram's recoverable trash."""
        _, auth_err = _require_project_owner(request, scope="projects:write", project_id=project_id)
        if auth_err is not None:
            return auth_err
        deps = await asyncio.to_thread(_wb_deps)
        wf = deps["wf"]

        try:
            body = await _json_body(request)
            src_rel = wf.validate_workbench_rel_path(str(body.get("path") or ""))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc), "code": "INVALID_REQUEST"}, status_code=400)

        result = await asyncio.to_thread(deps["delete_entry"], project_id, src_rel)
        if result.get("error"):
            return _refusal_response(result["error"])
        if deps["remote"].target(project_id) is None:
            root, _name, _err = await asyncio.to_thread(deps["project_info"], project_id)
            _notify_workbench_paths(root, src_rel)
        return JSONResponse({"ok": True, "path": src_rel, "trash_entry_id": result.get("trash_entry_id")})

    @router.post("/api/projects/{project_id}/workbenches/pin")
    async def pin_to_project_workbench(project_id: str, request: Request):
        """Pin a text note or project file card directly into a project workbench."""
        _, auth_err = _require_project_owner(request, scope="projects:write", project_id=project_id)
        if auth_err is not None:
            return auth_err
        deps = await asyncio.to_thread(_wb_deps)
        os_mod = deps["os"]
        wf = deps["wf"]

        if deps["remote"].target(project_id) is not None:
            return JSONResponse(
                {"ok": False, "error": "Pinning to workbenches on remote machines is not supported yet.", "code": "REMOTE_UNSUPPORTED"},
                status_code=400,
            )
        root, _name, error = await asyncio.to_thread(deps["project_info"], project_id)
        if error or not root:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)

        try:
            body = await _json_body(request)
            kind = str(body.get("kind") or "").strip().lower()
            if kind not in ("text", "file"):
                raise ValueError("kind must be 'text' or 'file'")
            color = body.get("color")
            node: dict[str, Any] = {"type": kind}
            if isinstance(color, str) and color.strip():
                node["color"] = color.strip()
            raw_file = ""
            if kind == "text":
                note_text = str(body.get("text") or "").strip()
                if not note_text:
                    raise ValueError("text is required when kind is 'text'")
                node["text"] = note_text
            else:
                raw_file = str(body.get("file") or "").strip()
                if not raw_file:
                    raise ValueError("file is required when kind is 'file'")

            requested_wb = str(body.get("workbench_path") or "").strip()
            create_new = bool(body.get("create_new"))

            def _pin_sync() -> tuple[int, dict[str, Any]]:
                real_root = os_mod.path.realpath(root)
                if kind == "file":
                    candidate = os_mod.path.realpath(
                        raw_file if os_mod.path.isabs(raw_file) else os_mod.path.join(real_root, raw_file)
                    )
                    if os_mod.path.commonpath([real_root, candidate]) != real_root or candidate == real_root:
                        return 400, {
                            "ok": False,
                            "error": "This file is outside the project folder and cannot be linked directly in a workbench.",
                            "code": "OUTSIDE_PROJECT",
                        }
                    rel_file = os_mod.path.relpath(candidate, real_root).replace(os_mod.sep, "/")
                    if os_mod.path.isdir(candidate):
                        rel_file = rel_file.rstrip("/") + "/"
                    node["file"] = rel_file
                created = False
                if requested_wb and not create_new:
                    wb_rel = wf.validate_workbench_rel_path(requested_wb)
                elif create_new:
                    wb_rel = wf.free_workbench_rel_path(real_root, f"{wf.WORKBENCH_FOLDER}/{wf.DEFAULT_WORKBENCH_NAME}")
                    created = True
                else:
                    existing = wf.find_workbenches(real_root).get("items") or []
                    if existing:
                        wb_rel = existing[0]["path"]
                    else:
                        wb_rel = wf.free_workbench_rel_path(real_root, f"{wf.WORKBENCH_FOLDER}/{wf.DEFAULT_WORKBENCH_NAME}")
                        created = True
                wb_abs = os_mod.path.realpath(os_mod.path.join(real_root, *wb_rel.split("/")))
                if os_mod.path.commonpath([real_root, wb_abs]) != real_root:
                    raise ValueError("workbench path escapes the project root")
                with wf.workbench_lock(wb_abs):
                    if os_mod.path.isfile(wb_abs):
                        doc, mtime = wf.read_canvas_with_mtime(wb_abs)
                    else:
                        doc, mtime = wf.empty_canvas(), None
                        created = True
                    next_doc, added_ids = wf.add_canvas_nodes(doc, [node])
                    wf.write_canvas_atomic(wb_abs, next_doc, notify=True, expected_mtime=mtime)
                if created:
                    _notify_workbench_paths(real_root, wb_rel)
                return 200, {"ok": True, "path": wb_rel, "node_id": added_ids[0], "created": created}

            status, payload = await asyncio.to_thread(_pin_sync)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc), "code": "INVALID_REQUEST"}, status_code=400)
        except FileExistsError as exc:
            return JSONResponse({"ok": False, "error": str(exc), "code": "CONFLICT"}, status_code=409)
        except OSError as exc:
            return JSONResponse({"ok": False, "error": str(exc), "code": "IO_ERROR"}, status_code=500)

        return JSONResponse(payload, status_code=status)

    def rule_files(project_id: str, body: dict[str, Any] | None = None) -> dict[str, Any] | None:
        from pathlib import Path

        from openprogram.runtime.context.prompt_assembly import project_rules

        project = project_store.get_project(project_id)
        if project is None:
            return None
        folder = Path(project.path) if project.path and not project.is_default else None
        found = project_rules.available(folder) if folder is not None and project_store.folder_is_here(project) else []
        if body is not None:
            project_rules.choose(project_id, [str(body["path"])], body["used"] is True)
        used = project_rules.chosen_paths(project_id)
        known = {rule.path for rule in found}
        return {"project_id": project_id, "files": [
            {"path": rule.path, "owner": project_rules.OWNERS[rule.owner], "globs": list(rule.globs),
             "about": rule.about, "applies": rule.applies, "used": rule.path in used, "missing": False}
            for rule in found] + [
            {"path": path, "owner": "", "globs": [], "about": "", "applies": "always", "used": True, "missing": True}
            for path in used if path not in known]}

    @router.get("/api/projects/{project_id}/rule-files")
    async def get_rule_files(project_id: str, request: Request):
        """The rule files other agents have in the project, and which of them it uses."""
        _, auth_err = _require_project_owner(request, scope="projects:read", project_id=project_id)
        if auth_err is not None:
            return auth_err
        result = await asyncio.to_thread(rule_files, project_id)
        return JSONResponse(result or {"ok": False, "error": "not_found"}, status_code=200 if result else 404,
                            headers={"Cache-Control": "no-store"})

    @router.post("/api/projects/{project_id}/rule-files")
    async def set_rule_file(project_id: str, request: Request):
        """``{path, used}``: use one of them in the project, or no longer. For the owner alone: it instructs their turns."""
        from openprogram.interfaces.server.rbac import limited_access

        if limited_access(request.scope):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        _, auth_err = _require_project_owner(request, scope="projects:write", project_id=project_id)
        if auth_err is not None:
            return auth_err
        body = await _json_body(request)
        if not isinstance(body.get("path"), str) or not body["path"] or not isinstance(body.get("used"), bool):
            return JSONResponse({"ok": False, "error": "path and used are needed"}, status_code=400)
        try:
            result = await asyncio.to_thread(rule_files, project_id, body)
        except OSError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
        return JSONResponse(result or {"ok": False, "error": "not_found"}, status_code=200 if result else 404)

    @router.get("/api/projects/{project_id}/work-board")
    async def get_work_board(project_id: str, request: Request, status: str | None = None):
        _, auth_err = _require_project_owner(request, scope="projects:read", project_id=project_id)
        if auth_err is not None:
            return auth_err

        def _load():
            board = work_board_for_project(project_id)
            return asdict(board.summary()), [asdict(item) for item in board.list_items(status=status)]

        try:
            summary, items = await asyncio.to_thread(_load)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({
            "project_id": project_id,
            "summary": summary,
            "items": items,
        })

    @router.post("/api/projects/{project_id}/work-board/items", openapi_extra=_openapi_body(WorkBoardItemCreateRequest))
    async def post_work_board_item(project_id: str, request: Request):
        actor, auth_err = _require_project_owner(request, project_id=project_id)
        if auth_err is not None:
            return auth_err
        try:
            body = await _json_body(request)
            title = str(body.get("title") or "").strip()
            if not title:
                raise ValueError("title is required")
            priority = _validate_int_field(body.get("priority"), "priority", default=0)
            required_skills = _validate_str_list(body.get("required_skills"), "required_skills")
            depends_on = _validate_str_list(body.get("depends_on"), "depends_on")
            metadata = body.get("metadata")
            if metadata is not None and not isinstance(metadata, dict):
                raise ValueError("metadata must be a JSON object")
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        def _create():
            from openprogram.programs.tools.planning.work_board.tasks import OWN_FIELDS
            from openprogram.state.authority import is_scoped_principal

            if own := sorted(OWN_FIELDS & set(metadata or {})):
                raise ValueError(f"metadata fields of the board itself: {', '.join(own)}")
            held = {"hold": True} if is_scoped_principal(actor) else {}
            board = work_board_for_project(project_id)
            return board.create_item(
                title,
                description=str(body.get("description") or ""),
                priority=priority,
                parent_id=body.get("parent_id"),
                required_skills=required_skills,
                metadata={**(metadata or {}), **held},
                depends_on=depends_on,
            )

        try:
            item = await asyncio.to_thread(_create)
        except (KeyError, ValueError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        payload = asdict(item)
        _emit_board(project_id, "created", {"item": payload})
        return JSONResponse({"ok": True, "item": payload}, status_code=201)

    @router.post("/api/projects/{project_id}/work-board/items/{item_id}/claim", openapi_extra=_openapi_body(WorkBoardClaimRequest))
    async def post_work_board_claim(project_id: str, item_id: str, request: Request):
        _, auth_err = _require_project_owner(request, project_id=project_id)
        if auth_err is not None:
            return auth_err
        try:
            body = await _json_body(request)
            owner_id = str(body.get("owner_id") or "").strip()
            if not owner_id:
                raise ValueError("owner_id is required")
            lease_seconds = _validate_positive_float(
                body.get("lease_seconds"),
                "lease_seconds",
                default=300.0,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        def _claim():
            board = work_board_for_project(project_id)
            return board.claim(item_id, owner_id, lease_seconds=lease_seconds)

        try:
            item = await asyncio.to_thread(_claim)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        if item is None:
            return JSONResponse({"ok": False, "error": tr("item not ready or already claimed", "这一项还没有准备好，或已被领取")}, status_code=409)
        payload = asdict(item)
        _emit_board(project_id, "claimed", {"item": payload})
        return JSONResponse({"ok": True, "item": payload})

    @router.post("/api/projects/{project_id}/work-board/items/{item_id}/transition", openapi_extra=_openapi_body(WorkBoardTransitionRequest))
    async def post_work_board_transition(project_id: str, item_id: str, request: Request):
        _, auth_err = _require_project_owner(request, project_id=project_id)
        if auth_err is not None:
            return auth_err
        try:
            body = await _json_body(request)
            status = str(body.get("status") or "").strip()
            if not status:
                raise ValueError("status is required")
            raw_lease = body.get("lease_seconds")
            lease_seconds = (
                _validate_positive_float(raw_lease, "lease_seconds", default=300.0)
                if raw_lease is not None
                else None
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        def _transition():
            from openprogram.programs.tools.planning.work_board.tasks import lease_refusal

            board = work_board_for_project(project_id)
            if refusal := lease_refusal(board, item_id):
                raise ValueError(refusal)
            return board.transition(
                item_id,
                status,
                owner_id=body.get("owner_id"),
                expected_owner_id=body.get("expected_owner_id"),
                note=str(body.get("note") or ""),
                output=body.get("output"),
                lease_seconds=lease_seconds,
            )

        try:
            updated = await asyncio.to_thread(_transition)
        except KeyError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        payload = asdict(updated)
        _emit_board(project_id, "transitioned", {"item": payload})
        return JSONResponse({"ok": True, "item": payload})

    @router.post("/api/projects/{project_id}/work-board/reclaim")
    async def post_work_board_reclaim(project_id: str, request: Request):
        _, auth_err = _require_project_owner(request, project_id=project_id)
        if auth_err is not None:
            return auth_err

        def _reclaim():
            board = work_board_for_project(project_id)
            return board.reclaim_expired_leases()

        try:
            reclaimed = await asyncio.to_thread(_reclaim)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        if reclaimed:
            _emit_board(project_id, "reclaimed", {"reclaimed": reclaimed})
        return JSONResponse({"ok": True, "reclaimed": reclaimed})

    @router.get("/api/projects/{project_id}/team")
    async def get_project_team(project_id: str, request: Request):
        _, auth_err = _require_project_owner(request, scope="team:read", project_id=project_id)
        if auth_err is not None:
            return auth_err

        def _status():
            coord = team_coordinator_for_project(project_id)
            return coord.team_status()

        try:
            return JSONResponse(await asyncio.to_thread(_status))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @router.post("/api/projects/{project_id}/team/members", openapi_extra=_openapi_body(TeamMemberRegisterRequest))
    async def post_team_member(project_id: str, request: Request):
        _, auth_err = _require_project_owner(request, project_id=project_id)
        if auth_err is not None:
            return auth_err
        try:
            body = await _json_body(request)
            member_id = str(body.get("member_id") or "").strip()
            if not member_id:
                raise ValueError("member_id is required")
            skills = _validate_str_list(body.get("skills"), "skills")
            max_concurrent = _validate_int_field(
                body.get("max_concurrent"),
                "max_concurrent",
                default=1,
                minimum=1,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        def _register():
            coord = team_coordinator_for_project(project_id)
            coord.register_member(
                TeamMember(
                    member_id=member_id,
                    role=str(body.get("role") or "agent"),
                    skills=skills,
                    max_concurrent=max_concurrent,
                )
            )
            return coord.team_status()

        try:
            team = await asyncio.to_thread(_register)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "team": team})

    @router.post("/api/projects/{project_id}/team/assign", openapi_extra=_openapi_body(TeamAssignRequest))
    async def post_team_assign(project_id: str, request: Request):
        _, auth_err = _require_project_owner(request, project_id=project_id)
        if auth_err is not None:
            return auth_err
        try:
            body = await _json_body(request)
            member_id = str(body.get("member_id") or "").strip()
            if not member_id:
                raise ValueError("member_id is required")
            lease_seconds = _validate_positive_float(
                body.get("lease_seconds"),
                "lease_seconds",
                default=300.0,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        def _assign():
            coord = team_coordinator_for_project(project_id)
            return coord.assign_next_ready(member_id, lease_seconds=lease_seconds)

        try:
            assigned = await asyncio.to_thread(_assign)
        except KeyError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        payload = asdict(assigned) if assigned is not None else None
        if payload is not None:
            _emit_board(project_id, "team_assigned", {"item": payload, "member_id": member_id})
        return JSONResponse({"ok": True, "item": payload})

    @router.post("/api/projects/{project_id}/team/handoff", openapi_extra=_openapi_body(TeamHandoffRequest))
    async def post_team_handoff(project_id: str, request: Request):
        _, auth_err = _require_project_owner(request, project_id=project_id)
        if auth_err is not None:
            return auth_err
        try:
            body = await _json_body(request)
            item_id = str(body.get("item_id") or "").strip()
            from_member_id = str(body.get("from_member_id") or "").strip()
            to_member_id = str(body.get("to_member_id") or "").strip()
            if not (item_id and from_member_id and to_member_id):
                raise ValueError("item_id, from_member_id, and to_member_id are required")
            lease_seconds = _validate_positive_float(
                body.get("lease_seconds"),
                "lease_seconds",
                default=300.0,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        def _handoff():
            coord = team_coordinator_for_project(project_id)
            return coord.handoff(
                item_id,
                from_member_id,
                to_member_id,
                note=str(body.get("note") or ""),
                lease_seconds=lease_seconds,
            )

        try:
            updated = await asyncio.to_thread(_handoff)
        except KeyError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        payload = asdict(updated)
        _emit_board(project_id, "team_handoff", {"item": payload, "to_member_id": to_member_id})
        return JSONResponse({"ok": True, "item": payload})

    @router.post("/api/projects/{project_id}/team/messages", openapi_extra=_openapi_body(TeamMessageCreateRequest))
    async def post_team_message(project_id: str, request: Request):
        _, auth_err = _require_project_owner(request, project_id=project_id)
        if auth_err is not None:
            return auth_err
        try:
            body = await _json_body(request)
            sender_id = str(body.get("sender_id") or "").strip()
            msg_body = str(body.get("body") or "")
            if not sender_id or not msg_body.strip():
                raise ValueError("sender_id and non-empty body are required")
            raw_recipient = body.get("recipient_id")
            if raw_recipient is not None and not isinstance(raw_recipient, str):
                raise ValueError("recipient_id must be a string or null")
            recipient_id = raw_recipient.strip() if isinstance(raw_recipient, str) and raw_recipient.strip() else None
            kind = str(body.get("kind") or "note").strip() or "note"
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        def _post():
            coord = team_coordinator_for_project(project_id)
            return coord.post_message(sender_id, msg_body, recipient_id=recipient_id, kind=kind)

        try:
            msg = await asyncio.to_thread(_post)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        payload = asdict(msg)
        _emit_board(project_id, "team_message", {"message": payload})
        return JSONResponse({"ok": True, "message": payload}, status_code=201)

    @router.get("/api/projects/{project_id}/team/messages")
    async def get_team_messages(
        project_id: str,
        request: Request,
        recipient_id: str | None = None,
        after_seq: int = 0,
    ):
        _, auth_err = _require_project_owner(request, scope="team:read", project_id=project_id)
        if auth_err is not None:
            return auth_err

        def _read():
            coord = team_coordinator_for_project(project_id)
            return [asdict(m) for m in coord.read_messages(recipient_id=recipient_id, after_seq=max(0, int(after_seq)))]

        try:
            messages = await asyncio.to_thread(_read)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({"project_id": project_id, "messages": messages})

    @router.post("/api/workspaces/{workspace_id}/purge", openapi_extra=_openapi_body(WorkspacePurgeRequest))
    async def post_workspace_purge(workspace_id: str, request: Request):
        actor, auth_err = _require_project_owner(request, scope="projects:write", workspace_id=workspace_id)
        if auth_err is not None:
            return auth_err
        role = str((actor or {}).get("role") or "owner").lower()
        if role not in {"owner", "admin"}:
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
        try:
            body = await _json_body(request)
            req_model = WorkspacePurgeRequest.model_validate(body)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        from openprogram.operations.workspace_purge import purge_workspace_data

        try:
            report = await asyncio.to_thread(
                purge_workspace_data,
                workspace_id,
                delete_sessions=req_model.delete_sessions,
                anonymize_audit=req_model.anonymize_audit,
                dry_run=req_model.dry_run,
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, **report})

    app.include_router(router)


__all__ = ["register"]
