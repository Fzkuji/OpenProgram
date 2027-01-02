"""Skills routes — list, CRUD, toggle, invoke-trace, remote discovery.

Designed to be mounted via ``register(app)`` from the FastAPI host.
Mirrors the pattern in :mod:`openprogram.interfaces.server.routes.settings.memory`.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import said
from openprogram.host._platform.filesystem import (
    deep_directory, filesystem_path, name_kept_by_windows,
)
from openprogram.state.files.text_encoding import read_text

from .project_scope import refuse_limited, requested_project

_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Persistence helpers — small JSON state files under ~/.openprogram/
# ---------------------------------------------------------------------------

def _state_root() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir()


def _discovery_path() -> Path:
    return _state_root() / "skills_discovery.json"


# A few well-known skill index URLs we ship by default so the Discovery
# panel isn't empty on first run. Each entry is `{url, label, description}`;
# the API still returns the flat URL list for back-compat, but
# /api/skills/discovery/suggested exposes the rich metadata for the UI.
DEFAULT_DISCOVERY_SUGGESTIONS: list[dict] = [
    {
        "url": "clawhub://",
        "label": "ClawHub",
        "slug": "clawhub",
        "description": "Public registry by openclaw — thousands of skills with stars, downloads and security scans. Browse trending or install any slug by name.",
    },
    {
        "url": "https://github.com/anthropics/skills/tree/main/skills",
        "label": "Anthropic Skills",
        "slug": "anthropic-skills",
        "description": "Official Anthropic skill collection — 18 skills covering PDF/DOCX/PPTX, frontend design, MCP, Claude API, and more.",
    },
    {
        "url": "https://github.com/obra/superpowers",
        "label": "Superpowers (obra)",
        "slug": "superpowers",
        "description": "Community-curated agent skills by Jesse Vincent — brainstorming, parallel agents, code review, plans.",
    },
    {
        "url": "https://github.com/daymade/claude-code-skills",
        "label": "daymade Skills Marketplace",
        "slug": "daymade-skills",
        "description": "Production-ready skill marketplace by daymade — 50+ skills organised as a plugin marketplace.",
    },
    {
        "url": "https://github.com/alirezarezvani/claude-skills",
        "label": "Reza's Mega Pack",
        "slug": "reza-claude-skills",
        "description": "Massive cross-agent collection by Alireza Rezvani — 300+ skills + 30+ agents + custom commands spanning engineering, marketing, product, compliance, research, finance.",
    },
    {
        "url": "https://github.com/Claude-Skills-Org/skills-main",
        "label": "Claude-Skills-Org",
        "slug": "claude-skills-org",
        "description": "Community skill collection — 16 skills curated by the Claude-Skills-Org collective.",
    },
]


def _load_discovery_sources() -> list[str]:
    p = _discovery_path()
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return list(data.get("sources", []))
    except Exception:
        return []


def _save_discovery_sources(sources: list[str]) -> None:
    p = _discovery_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"sources": sources}, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# WebSocket broadcast — server.py exposes a global ``_broadcast(json_str)``;
# we serialise our event payload and call it. Falls back to a no-op if the
# server module hasn't initialised yet (e.g. during pytest import).
# ---------------------------------------------------------------------------

def _emit(event: str, data: dict) -> None:
    try:
        from openprogram.interfaces.server import server as _server
        import json as _json
        _server._broadcast(_json.dumps({"type": event, **data}, default=str))
    except Exception:
        # Server not initialised (tests, CLI); clients refetch on load.
        _log.debug("%s broadcast skipped", event, exc_info=True)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

# Whose files the interface may change; a plugin's are the plugin's.
_WRITABLE = ("project", "user", "remote-cache")


def _listed(project) -> list:
    """What the interface shows: every skill that may be opened, one per
    name, and besides them each one that waits for the person's trust."""
    from openprogram.extensions.skills.loader import all_skills, merged
    from openprogram.state.store.project.current import folder_of

    found = all_skills(folder_of(project))
    return merged(s for s in found if s.trusted) + merged(s for s in found if not s.trusted)


def _named(name: str, project, source: str = ""):
    """The listed skill of this name; ``source`` tells two of one name apart."""
    return next((s for s in _listed(project) if s.name == name and source in ("", s.source)), None)


def _view(skill, disabled: set[str]) -> dict:
    view = skill.to_dict()
    view["enabled"] = skill.name not in disabled
    return view


async def _json_object(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _create(body: dict) -> JSONResponse:
    from openprogram.extensions.skills.loader import user_dir

    raw = str(body.get("name") or "").strip().strip("/")
    # Allow hierarchical names like "research/literature/survey".
    segments = [seg for seg in raw.split("/") if seg]
    if not segments or any(
            seg.startswith(".") or "\\" in seg or name_kept_by_windows(seg) != seg for seg in segments):
        return JSONResponse(content={"error": "invalid name"}, status_code=400)
    name = "/".join(segments)
    # A skill made in the UI belongs to this instance, not to whatever
    # folder the server process happens to run in.
    skill_md = user_dir() / Path(*segments) / "SKILL.md"
    folder = deep_directory(skill_md.parent)
    if (folder / "SKILL.md").exists() or _named(name, None) is not None:
        return JSONResponse(content={"error": "skill already exists"}, status_code=409)
    folder.mkdir(parents=True, exist_ok=True)
    fm_lines = ["---", f"name: {name}", f'description: "{body.get("description", "")}"']
    if category := body.get("category", ""):
        fm_lines.append(f"category: {category}")
    fm_lines.append("---")
    text = "\n".join(fm_lines) + "\n\n" + (body.get("body") or "")
    (folder / "SKILL.md").write_text(text, encoding="utf-8", newline="")
    _emit("skills:changed", {"name": name})
    return JSONResponse(content={"ok": True, "path": str(skill_md)})


def _rewrite(request: Request, name: str, project_id: str, source: str, body: dict) -> JSONResponse:
    """Overwrite SKILL.md body in-place. Only project / user /
    remote-cache sources are mutable; plugin-provided skills are read-only.
    A skill that was trusted stays so with the text the person wrote."""
    from openprogram.extensions.skills.loader import text_sha256
    from openprogram.extensions.skills.trust import trust

    project, error = requested_project(request, project_id, scope="projects:write")
    if error is not None:
        return error
    s = _named(name, project, source)
    if s is None:
        return JSONResponse(content={"error": "not found"}, status_code=404)
    if s.source not in _WRITABLE:
        return JSONResponse(content={"error": f"source {s.source!r} is read-only"}, status_code=400)
    new_text = body.get("content")
    if not isinstance(new_text, str):
        return JSONResponse(content={"error": "'content' (string) required"}, status_code=400)
    try:
        # Line ends as given: Windows would write ``\r\n`` as ``\r\r\n``.
        Path(filesystem_path(s.path)).write_text(new_text, encoding="utf-8", newline="")
    except OSError as e:
        return JSONResponse(content={"error": f"write failed: {e}"}, status_code=500)
    if s.trusted:
        # As the loader reads the file back: with ``\n`` line ends.
        text = new_text.replace("\r\n", "\n").replace("\r", "\n")
        try:
            trust(replace(s, sha256=text_sha256(text)))
        except OSError as e:
            return JSONResponse(content={"error": said(e)}, status_code=503)
    _emit("skills:changed", {"name": name})
    return JSONResponse(content={"ok": True, "path": s.path})


def _read_trace(name: str, limit: int) -> list[dict]:
    from openprogram.extensions.skills.tool import read_trace

    return read_trace(name, limit=limit)


def _switch(name: str, body: dict) -> JSONResponse:
    """Switch a skill on or off for every Agent; without ``enabled``, the other way."""
    from openprogram.extensions.skills.loader import switch

    want = switch(name, bool(body["enabled"]) if "enabled" in body else None)
    _emit("skills:changed", {"name": name})
    return JSONResponse(content={"name": name, "enabled": want})


def _trust(request: Request, name: str, body: dict) -> JSONResponse:
    """The person's word on a skill that comes with a project, or on one from
    elsewhere that waits for it (``trust.refusal``). ``sha256`` is of the
    text they were shown: when the file has changed since, nothing is
    trusted (409). ``{"trusted": false}`` takes the trust back."""
    from openprogram.extensions.skills.trust import may_open, trust, withdraw

    project, error = requested_project(request, str(body.get("project_id") or ""), scope="projects:write")
    if error is not None:
        return error
    s = _named(name, project, str(body.get("source") or ""))
    if s is None:
        return JSONResponse(content={"error": "not found"}, status_code=404)
    want = body.get("trusted") is not False
    if not want and s.source != "project":
        # The others were installed on request; removing them undoes that.
        return JSONResponse(content={"error": "delete the skill instead"}, status_code=400)
    if want and body.get("sha256") != s.sha256:
        return JSONResponse(
            content={"error": "The skill changed since you read it.", "code": "skill_changed"},
            status_code=409,
        )
    try:
        (trust if want else withdraw)(s)
    except OSError as e:
        return JSONResponse(content={"error": said(e)}, status_code=503)
    _emit("skills:changed", {"name": name})
    return JSONResponse(content={"name": name, "trusted": may_open(s)})


def register(app):
    @app.get("/api/skills")
    def list_skills_endpoint(request: Request, project_id: str = "", session_id: str = ""):
        """The skills, with those of the project ``project_id`` names or
        ``session_id`` belongs to. ``trusted`` is false for one that is
        shown here only: no conversation is offered it."""
        from openprogram.extensions.skills.loader import disabled_names
        project, error = requested_project(request, project_id, session_id)
        if error is not None:
            return error
        disabled = disabled_names()
        out = [_view(s, disabled) for s in _listed(project)]
        for view in out:
            view.pop("body", None)
        return JSONResponse(content=out)

    @app.get("/api/skills/_search")
    def skills_search(request: Request, q: str = "", body: bool = False, limit: int = 50, project_id: str = ""):
        """Full-text search across all skills. By default only matches
        ``name`` / ``description`` / ``leaf`` (cheap). Pass ``body=true``
        to also grep the SKILL.md body (reads every file on disk)."""
        project, error = requested_project(request, project_id)
        if error is not None:
            return error
        query = (q or "").strip().lower()
        found = _listed(project)
        if not query:
            return JSONResponse(content=[s.to_dict() for s in found[:limit]])
        out = []
        for s in found:
            if (
                query in s.name.lower()
                or query in s.leaf.lower()
                or query in (s.description or "").lower()
                or (body and query in (s.body or "").lower())
            ):
                out.append(s.to_dict())
            if len(out) >= limit:
                break
        return JSONResponse(content=out)

    # NOTE: discovery routes MUST be declared before the {name:path} catchall
    # below, otherwise FastAPI matches them as if the literal string "discovery"
    # were a skill name and returns 404.

    @app.get("/api/skills/discovery/suggested")
    def list_discovery_suggested():
        added = set(_load_discovery_sources())
        out = [
            {**entry, "added": entry["url"] in added}
            for entry in DEFAULT_DISCOVERY_SUGGESTIONS
        ]
        return JSONResponse(content=out)

    @app.get("/api/skills/discovery/sources")
    def list_discovery_sources():
        return JSONResponse(content=_load_discovery_sources())

    @app.post("/api/skills/discovery/sources")
    async def add_or_remove_discovery_source(request: Request):
        if (refused := refuse_limited(request)) is not None:
            return refused
        body = await request.json()
        action = body.get("action", "add")
        url = (body.get("url") or "").strip()
        if not url:
            return JSONResponse(content={"error": "url required"}, status_code=400)
        sources = _load_discovery_sources()
        if action == "remove":
            sources = [s for s in sources if s != url]
        else:
            if url not in sources:
                sources.append(url)
        _save_discovery_sources(sources)
        return JSONResponse(content=sources)

    @app.post("/api/skills/discovery/pull")
    async def pull_discovery(request: Request):
        if (refused := refuse_limited(request)) is not None:
            return refused
        from openprogram.extensions.skills.discovery import pull
        body = await request.json()
        url = (body.get("url") or "").strip()
        namespace = body.get("namespace")
        if namespace is not None:
            namespace = str(namespace).strip()
        if not url:
            return JSONResponse(content={"error": "url required"}, status_code=400)
        try:
            pulled = await asyncio.to_thread(pull, url, namespace=namespace)
        except Exception as e:
            return JSONResponse(
                content={"error": f"{type(e).__name__}: {e}"}, status_code=502,
            )
        _emit("skills:changed", {"pulled": pulled})
        return JSONResponse(content={"pulled": pulled})

    @app.get("/api/skills/discovery/browse")
    async def browse_discovery(url: str = ""):
        from openprogram.extensions.skills.discovery import browse
        url = (url or "").strip()
        if not url:
            return JSONResponse(content={"error": "url required"}, status_code=400)
        try:
            entries = await asyncio.to_thread(browse, url)
        except Exception as e:
            return JSONResponse(
                content={"error": f"{type(e).__name__}: {e}"}, status_code=502,
            )
        return JSONResponse(content={"url": url, "entries": entries})

    @app.get("/api/skills/discovery/diff")
    async def diff_discovery(url: str = "", namespace: str | None = None):
        from openprogram.extensions.skills.discovery import diff
        url = (url or "").strip()
        if not url:
            return JSONResponse(content={"error": "url required"}, status_code=400)
        try:
            result = await asyncio.to_thread(diff, url, namespace=namespace)
        except Exception as e:
            return JSONResponse(
                content={"error": f"{type(e).__name__}: {e}"}, status_code=502,
            )
        return JSONResponse(content={"url": url, **result})

    @app.post("/api/skills/discovery/install")
    async def install_discovery(request: Request):
        if (refused := refuse_limited(request)) is not None:
            return refused
        from openprogram.extensions.skills.discovery import install_one
        body = await request.json()
        url = (body.get("url") or "").strip()
        name = (body.get("name") or "").strip()
        namespace = body.get("namespace")
        if namespace is not None:
            namespace = str(namespace).strip()
        if not url or not name:
            return JSONResponse(
                content={"error": "url and name required"}, status_code=400,
            )
        try:
            installed = await asyncio.to_thread(install_one, url, name, namespace=namespace)
        except Exception as e:
            return JSONResponse(
                content={"error": f"{type(e).__name__}: {e}"}, status_code=502,
            )
        if installed is None:
            return JSONResponse(
                content={"error": f"skill not found in source: {name}"},
                status_code=404,
            )
        _emit("skills:changed", {"installed": installed})
        return JSONResponse(content={"installed": installed})

    # Before the route of the skill itself, whose name takes slashes and would match this path too.
    @app.get("/api/skills/{name:path}/file")
    def get_skill_file(name: str, request: Request, path: str | None = None,
                       project_id: str = "", source: str = ""):
        """Read a single companion file under a skill's directory (e.g.
        ``references/foo.md``). Path is sandboxed to the skill dir. Without
        ``path`` the address is that of a skill whose last folder is ``file``."""
        if path is None:
            return get_skill_endpoint(f"{name}/file", request, project_id, source)
        project, error = requested_project(request, project_id)
        if error is not None:
            return error
        s = _named(name, project, source)
        if s is None:
            return JSONResponse(content={"error": "not found"}, status_code=404)
        root = deep_directory(Path(s.path).parent).resolve()
        target = (root / path).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return JSONResponse(content={"error": "invalid path"}, status_code=400)
        if not target.is_file():
            return JSONResponse(content={"error": "file not found"}, status_code=404)
        try:
            text = read_text(target)
        except (OSError, UnicodeError) as e:
            return JSONResponse(content={"error": str(e)}, status_code=500)
        return JSONResponse(content={"path": path, "content": text})

    @app.get("/api/skills/{name:path}")
    def get_skill_endpoint(name: str, request: Request, project_id: str = "", source: str = ""):
        from openprogram.extensions.skills.loader import disabled_names, skill_resource_tree, text_sha256
        from openprogram.extensions.skills.tool import _read_skill_text
        from openprogram.extensions.skills.trust import held, problem
        from openprogram.state.safeguards.skill_scanner import what
        project, error = requested_project(request, project_id)
        if error is not None:
            return error
        s = _named(name, project, source)
        if s is None:
            return JSONResponse(content={"error": "not found"}, status_code=404)
        disabled = disabled_names()
        shown = {"sha256": s.sha256}
        if not s.trusted:
            # The whole text, front matter included: what trusting it pins.
            text = _read_skill_text(s)
            shown = {"sha256": text_sha256(text), "text": text, "problem": said(problem(s)), "held": [
                {**found, "what": said(what(found))} for found in held(s)]}
        return JSONResponse(content={
            "name": s.name,
            "description": s.description,
            "category": s.category,
            "optional": s.optional,
            "allowed_tools": s.allowed_tools,
            "triggers": s.triggers,
            "version": s.version,
            "source": s.source,
            "path": s.path,
            "body": s.body,
            "resources": skill_resource_tree(s),
            "enabled": s.name not in disabled,
            "aliases": s.aliases,
            "trusted": s.trusted,
            **shown,
        })

    # The four writes below read their body here and do the rest, which waits
    # for the disk, in ``_create``, ``_rewrite``, ``_switch`` and ``_trust``.

    @app.post("/api/skills")
    async def create_skill_endpoint(request: Request):
        return refuse_limited(request) or await asyncio.to_thread(_create, await _json_object(request))

    @app.put("/api/skills/{name:path}")
    async def update_skill_endpoint(name: str, request: Request, project_id: str = "", source: str = ""):
        return refuse_limited(request) or await asyncio.to_thread(
            _rewrite, request, name, project_id, source, await _json_object(request))

    @app.post("/api/skills/{name:path}/toggle")
    async def toggle_skill_endpoint(name: str, request: Request):
        return refuse_limited(request) or await asyncio.to_thread(_switch, name, await _json_object(request))

    @app.post("/api/skills/{name:path}/trust")
    async def trust_skill_endpoint(name: str, request: Request):
        return refuse_limited(request) or await asyncio.to_thread(
            _trust, request, name, await _json_object(request))

    @app.delete("/api/skills/{name:path}")
    def delete_skill_endpoint(name: str, request: Request, project_id: str = "", source: str = ""):
        from openprogram.extensions.skills.loader import delete_files
        from openprogram.extensions.skills.trust import forget
        if (refused := refuse_limited(request)) is not None:
            return refused
        project, error = requested_project(request, project_id, scope="projects:write")
        if error is not None:
            return error
        s = _named(name, project, source)
        if s is None:
            return JSONResponse(content={"error": "not found"}, status_code=404)
        if s.source not in _WRITABLE:
            return JSONResponse(
                content={"error": f"cannot delete skill from source '{s.source}'"},
                status_code=400,
            )
        if s.source == "user" and s.path_segments[0] == "routines":
            # With its schedule, which would go on asking for a skill that is gone.
            from openprogram.extensions.skills.routines import end_schedule

            end_schedule(s.leaf)
        delete_files(s)
        forget(s)
        _emit("skills:changed", {"name": name})
        return JSONResponse(content={"ok": True})

    @app.post("/api/skills/{name:path}/invoke-trace")
    async def skill_invoke_trace(name: str, request: Request):
        limit = int((await _json_object(request)).get("limit", 50))
        return JSONResponse(content=await asyncio.to_thread(_read_trace, name, limit))
