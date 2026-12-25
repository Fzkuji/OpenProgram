"""The researches of a conversation: their state, reports, sources and the person's changes.

A turn is never begun here. Starting, continuing and writing a report are
messages of the conversation (``/research start``), sent like any other, so
the turn has the model, tools and permissions chosen there.
"""
from __future__ import annotations

from urllib.parse import quote

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from openprogram.host._platform.language import chinese_of
from openprogram.host import runtime_facts
from openprogram.interfaces.server.rbac import authorize_session_request


def _parts():
    """The research package, with the Programs loaded first: they register what its record is read with."""
    runtime_facts.load_programs()
    from openprogram.programs.tools.knowledge.research import control, export, state

    return control, export, state


def _refused(exc: Exception, status: int = 409) -> JSONResponse:
    return JSONResponse({"error": str(exc), "error_zh": chinese_of(exc) or str(exc)}, status_code=status)


def _missing(what: str = "research") -> JSONResponse:
    return JSONResponse({"error": f"{what} not found"}, status_code=404)


def register(app):
    # Plain functions: FastAPI runs them in its thread pool, so a read of the
    # conversation's record never holds the event loop.
    @app.get("/api/sessions/{session_id}/research")
    def list_research(session_id: str, request: Request):
        _, refused = authorize_session_request(request, session_id, "chat:read")
        if refused is not None:
            return refused
        _, _, state = _parts()
        items = [state.settled(session_id, item) or item for item in state.load(session_id)]
        return JSONResponse({"items": [state.summary(item) for item in reversed(items)]})

    @app.get("/api/sessions/{session_id}/research/{research_id}")
    def get_research(session_id: str, research_id: str, request: Request):
        """One research with every source and search, and its report when it has one (``version`` picks an older one)."""
        _, refused = authorize_session_request(request, session_id, "chat:read")
        if refused is not None:
            return refused
        control, export, state = _parts()
        item = state.settled(session_id, state.find(session_id, research_id))
        if item is None:
            return _missing()
        version = request.query_params.get("version") or ""
        report = control.read_report(session_id, item["id"], int(version) if version.isdigit() else None)
        shown = None
        if report is not None:
            language = report.get("language") or "en"
            cited, others = export.numbered(report)
            shown = {**{key: value for key, value in report.items() if key not in ("text", "sources")},
                     "html": export.body_html(report, language), "about": export.about(report, language), "cited": cited, "others": others}
        return JSONResponse({"research": {**state.summary(item), "sources": item.get("sources") or [],
                                          "searches": item.get("searches") or []}, "report": shown})

    @app.get("/api/sessions/{session_id}/research/{research_id}/sources/{number}")
    def get_source(session_id: str, research_id: str, number: int, request: Request):
        """The text of a source as it was read."""
        _, refused = authorize_session_request(request, session_id, "chat:read")
        if refused is not None:
            return refused
        _, _, state = _parts()
        item = state.find(session_id, research_id)
        source = next((one for one in (item or {}).get("sources") or [] if one["n"] == number), None)
        if source is None:
            return _missing("source")
        return JSONResponse({"source": source, "text": state.read_part(session_id, research_id, f"source-{number}.txt") or ""})

    @app.get("/api/sessions/{session_id}/research/{research_id}/export")
    def export_report(session_id: str, research_id: str, request: Request, format: str = "md", version: int | None = None):
        _, refused = authorize_session_request(request, session_id, "chat:read")
        if refused is not None:
            return refused
        control, export, state = _parts()
        if format not in export.FORMATS:
            return JSONResponse({"error": f"format must be one of {', '.join(export.FORMATS)}"}, status_code=400)
        if state.find(session_id, research_id) is None:
            return _missing()
        report = control.read_report(session_id, research_id, version)
        if report is None:
            return _missing("report")
        from openprogram.host.resources.page_pdf import NoBrowser

        try:
            content = export.export(report, format, report.get("language") or "en")
        except NoBrowser as exc:
            return JSONResponse({"error": str(exc), "code": "no_browser"}, status_code=409)
        except (OSError, RuntimeError) as exc:
            return JSONResponse({"error": str(exc), "code": "export_failed"}, status_code=500)
        name = export.file_name(report, format)
        return Response(content=content, media_type=export.FORMATS[format], headers={
            "Content-Disposition": f"attachment; filename=\"research.{format}\"; filename*=UTF-8''{quote(name)}",
            "X-Content-Type-Options": "nosniff"})

    @app.post("/api/sessions/{session_id}/research/{research_id}")
    def change_research(session_id: str, research_id: str, request: Request, body: dict = None):
        """``plan`` (title, questions, approach, revision), ``limits`` (minutes, cost_usd, sources), ``finish`` while it
        searches, ``cancel`` or ``delete``. For the owner alone: the agent works by the plan with their rights."""
        _, refused = authorize_session_request(request, session_id, "chat:write", owner_only=True)
        if refused is not None:
            return refused
        control, _, state = _parts()
        given = body or {}
        action = str(given.get("action") or "")
        if state.find(session_id, research_id) is None:
            return _missing()
        try:
            if action == "plan":
                item = control.set_plan(session_id, research_id, title=given.get("title"), questions=given.get("questions"),
                                        approach=given.get("approach"), revision=given.get("revision"))
            elif action == "limits":
                item = control.set_limits(session_id, research_id, {key: given[key] for key in state.LIMIT_KEYS if key in given})
            elif action == "finish":
                item = state.find(session_id, research_id) or {}
                if item.get("status") not in state.WORKING:
                    raise state.ResearchError("The agent does not search now. Send /research finish to have the report written.",
                                              "Agent 现在没有在搜索。发送 /research finish 可以让它写报告。")
                item, _ = control.finish(session_id, research_id)
            elif action == "cancel":
                item = control.cancel(session_id, research_id)
            elif action == "delete":
                control.remove(session_id, research_id)
                return JSONResponse({"deleted": research_id})
            else:
                return JSONResponse({"error": "unknown action"}, status_code=400)
        except state.ResearchError as exc:
            return _refused(exc)
        return JSONResponse({"research": state.summary(item)})
