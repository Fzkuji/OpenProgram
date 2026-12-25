"""Unified flat-style AI project logo generation.

Coordinates text-to-image model discovery, lightweight agentic inspection of
a project's folder and metadata, unified flat App Icon prompt synthesis, and
atomic logo persistence under ``<state>/projects/<project-id>/``.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote

from openprogram.host._platform.language import tr
from openprogram.state.user import config as state_config
from openprogram.state.paths import get_config_path, get_state_dir
from openprogram.state.store.project import project_store

_log = logging.getLogger(__name__)

#: Curated modern flat App Icon palette: vivid yet balanced hues that remain
#: legible at 16px in the sidebar and 40px on mobile.
FLAT_PALETTE: tuple[tuple[str, str], ...] = (
    ("Cobalt Blue", "#3B82F6"),
    ("Indigo", "#6366F1"),
    ("Violet", "#8B5CF6"),
    ("Rose", "#F43F5E"),
    ("Coral Orange", "#F97316"),
    ("Amber", "#F59E0B"),
    ("Emerald", "#10B981"),
    ("Teal", "#14B8A6"),
    ("Sky Cyan", "#0EA5E9"),
    ("Slate Blue", "#475569"),
)

_PALETTE_BY_NAME: dict[str, tuple[str, str]] = {
    name.lower(): (name, hex_code) for name, hex_code in FLAT_PALETTE
}

_CONCEPT_SYSTEM_PROMPT = (
    "You design unified minimalist flat-style App Icons for software and research projects.\n"
    "Given a project's name, description, directory summary, and optional user hint, "
    "choose ONE concrete, recognizable geometric symbol (4 to 14 English words, purely visual, "
    "with ZERO text, letters, numbers, or brand logos) and ONE background color from the allowed palette.\n"
    f"Allowed colors: {', '.join(name for name, _ in FLAT_PALETTE)}.\n"
    'Respond ONLY with valid JSON: {"symbol": "<visual symbol description>", "color": "<palette color name>"}.'
)

_in_flight_lock = threading.Lock()
_in_flight: set[str] = set()
_background_tasks: set[asyncio.Task[Any]] = set()


class ProjectLogoError(RuntimeError):
    """Domain error raised during project logo generation."""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def available_image_models() -> list[dict[str, Any]]:
    """Return configured text-to-image models, default model first."""
    from openprogram.models.gateway import image_models

    try:
        return list(image_models.image_models())
    except Exception:
        _log.debug("failed to query available image models", exc_info=True)
        return []


def default_image_model() -> str:
    """Return the gateway's default ``provider/model`` image drawer, or ``""``."""
    from openprogram.models.gateway import image_models

    try:
        return str(image_models.drawer() or "")
    except Exception:
        _log.debug("failed to resolve default image model", exc_info=True)
        return ""


def has_image_model() -> bool:
    """True when at least one text-to-image model is enabled and configured."""
    return bool(default_image_model())


def auto_generate_enabled() -> bool:
    """Whether newly added projects automatically generate a flat logo."""
    try:
        cfg = state_config.read_config()
    except Exception:
        return True
    projects_cfg = cfg.get("projects")
    if isinstance(projects_cfg, dict) and "auto_generate_logo" in projects_cfg:
        return bool(projects_cfg["auto_generate_logo"])
    return True


def generating_project_ids() -> list[str]:
    """Return sorted project IDs currently generating a logo."""
    with _in_flight_lock:
        return sorted(_in_flight)


_CAPABILITIES_CACHE_TTL_SECONDS = 60.0
_capabilities_lock = threading.Lock()
_capabilities_cache: tuple[tuple, float, dict[str, Any]] | None = None
_capabilities_inflight: dict[tuple, threading.Event] = {}


def _path_mtime_key(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _compute_logo_capabilities() -> dict[str, Any]:
    from openprogram.models.gateway import image_models

    models = available_image_models()
    # When the default gateway helpers are active, image_models() already places
    # the default drawer first, avoiding a second full media_models("image") scan.
    if (
        available_image_models.__module__ == __name__
        and default_image_model.__module__ == __name__
        and image_models.image_models.__module__ == "openprogram.models.gateway.image_models"
        and image_models.drawer.__module__ == "openprogram.models.gateway.image_models"
    ):
        default_model = str(models[0]["id"]) if models else ""
    else:
        default_model = default_image_model()
    return {
        "available": bool(default_model),
        "default_model": default_model,
        "models": models,
        "auto_generate": auto_generate_enabled(),
    }


def logo_capabilities_summary() -> dict[str, Any]:
    """Return logo capability metadata with single-flight coalescing and no lock held during I/O."""
    from openprogram.models.gateway import image_models

    global _capabilities_cache
    key = (
        _path_mtime_key(get_config_path()),
        _path_mtime_key(get_state_dir() / "auth"),
        id(available_image_models),
        id(default_image_model),
        id(auto_generate_enabled),
        id(image_models.drawer),
        id(image_models.image_models),
    )
    now = time.monotonic()
    wait_event: threading.Event | None = None
    own_event: threading.Event | None = None
    with _capabilities_lock:
        cached = _capabilities_cache
        if cached is not None and cached[0] == key and now < cached[1]:
            base = dict(cached[2])
        else:
            existing = _capabilities_inflight.get(key)
            if existing is not None:
                if cached is not None and cached[0] == key:
                    # Stale-while-revalidate: return cached value without piling up threads.
                    base = dict(cached[2])
                else:
                    wait_event = existing
                    base = None
            else:
                own_event = threading.Event()
                _capabilities_inflight[key] = own_event
                base = None

    if base is None:
        if wait_event is not None:
            wait_event.wait(timeout=15.0)
            with _capabilities_lock:
                cached = _capabilities_cache
                if cached is not None and cached[0] == key:
                    base = dict(cached[2])
            if base is None:
                base = _compute_logo_capabilities()
        else:
            assert own_event is not None
            try:
                base = _compute_logo_capabilities()
                with _capabilities_lock:
                    _capabilities_cache = (
                        key,
                        time.monotonic() + _CAPABILITIES_CACHE_TTL_SECONDS,
                        base,
                    )
            finally:
                with _capabilities_lock:
                    if _capabilities_inflight.get(key) is own_event:
                        _capabilities_inflight.pop(key, None)
                own_event.set()
    return {
        **base,
        "generating": generating_project_ids(),
    }


def logo_url_for(project: Any) -> str:
    """Return the authenticated API URL for ``project``'s logo, or ``""``."""
    logo_file = getattr(project, "logo_file", "") or ""
    logo_version = getattr(project, "logo_version", "") or ""
    if not logo_file or not logo_version:
        return ""
    return f"/api/projects/{quote(str(project.id), safe='')}/logo?v={quote(logo_version, safe='')}"


def pick_palette(project_id: str, project_name: str, preferred_name: str = "") -> tuple[str, str]:
    """Pick a palette ``(name, hex)`` by preference, else deterministically."""
    cleaned = (preferred_name or "").strip().lower()
    if cleaned in _PALETTE_BY_NAME:
        return _PALETTE_BY_NAME[cleaned]
    for key, pair in _PALETTE_BY_NAME.items():
        if cleaned and (cleaned in key or key in cleaned):
            return pair
    digest = hashlib.sha256(f"{project_id}:{project_name}".encode("utf-8")).digest()
    return FLAT_PALETTE[digest[0] % len(FLAT_PALETTE)]


def build_logo_prompt(subject: str, color_name: str, color_hex: str) -> str:
    """Build a strict, unified modern flat App Icon prompt."""
    clean_subject = re.sub(r"\s+", " ", (subject or "").strip()) or "abstract geometric prism"
    return (
        f"Minimalist modern flat App Icon logo on a full-bleed solid {color_name} ({color_hex}) "
        f"background with a very subtle smooth tonal gradient. "
        f"Centered single bold geometric flat vector symbol depicting {clean_subject}, "
        "drawn in crisp pure white (#FFFFFF) with at most one subtle translucent white accent shape. "
        "Simple clean silhouette occupying about 55 percent of the canvas with generous uniform margins "
        "so it stays sharp and legible at 16px icon size. "
        "Flat 2D Swiss vector design, uniform stroke weights, smooth geometry. "
        "No text, no letters, no numbers, no words, no watermark, no rounded frame, no outer border, "
        "no 3D rendering, no drop shadow, no photorealism."
    )


def sniff_image_mime(raw: bytes) -> Optional[str]:
    """Detect PNG, JPEG, or WebP from magic bytes."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _read_bounded_text(path: Path, limit: int = 1200) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return handle.read(limit)
    except OSError:
        return ""


def _read_manifest_summary(folder: Path) -> str:
    pkg = folder / "package.json"
    if pkg.is_file():
        raw = _read_bounded_text(pkg, 4000)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            parts = [str(data.get("description") or "").strip()]
            deps = list((data.get("dependencies") or {}).keys())[:8]
            if deps:
                parts.append("deps: " + ", ".join(deps))
            text = " | ".join(p for p in parts if p)
            if text:
                return text[:500]
    pyproject = folder / "pyproject.toml"
    if pyproject.is_file():
        raw = _read_bounded_text(pyproject, 2000)
        match = re.search(r'(?m)^description\s*=\s*"([^"]+)"', raw)
        if match:
            return match.group(1).strip()[:400]
    return ""


def inspect_project_context(project: Any) -> dict[str, Any]:
    """Gather lightweight non-intrusive context about ``project`` for icon design."""
    context: dict[str, Any] = {
        "project_id": str(getattr(project, "id", "") or ""),
        "name": str(getattr(project, "name", "") or "").strip() or "Project",
        "description": str(getattr(project, "description", "") or "").strip()[:500],
        "files": [],
        "summary": "",
    }
    raw_path = str(getattr(project, "path", "") or "").strip()
    if not raw_path or not project_store.folder_is_here(project):
        return context
    folder = Path(raw_path).expanduser()
    if not folder.is_dir():
        return context
    try:
        entries = sorted(
            entry.name
            for entry in folder.iterdir()
            if not entry.name.startswith(".")
        )[:25]
        context["files"] = entries
    except OSError:
        pass

    snippets: list[str] = []
    manifest = _read_manifest_summary(folder)
    if manifest:
        snippets.append(manifest)
    for readme_name in ("README.md", "README.zh.md", "readme.md"):
        readme = folder / readme_name
        if readme.is_file():
            excerpt = _read_bounded_text(readme, 1200).strip()
            if excerpt:
                snippets.append(excerpt[:800])
            break
    context["summary"] = "\n".join(snippets)[:1200]
    return context


def _parse_concept_json(raw_text: str) -> Optional[dict[str, str]]:
    text = (raw_text or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if fenced:
        text = fenced.group(1)
    elif not text.startswith("{"):
        brace = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if brace:
            text = brace.group(0)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    symbol = str(parsed.get("symbol") or "").strip()
    color = str(parsed.get("color") or "").strip()
    if not symbol:
        return None
    return {"symbol": symbol[:160], "color": color}


def _fallback_symbol(context: dict[str, Any], hint: str) -> str:
    clean_hint = re.sub(r"\s+", " ", (hint or "").strip())
    if clean_hint:
        return f"clean geometric emblem inspired by {clean_hint[:120]}"
    name = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff _-]+", " ", context.get("name") or "project").strip()
    desc = re.sub(r"\s+", " ", (context.get("description") or "").strip())
    if desc:
        return f"minimal geometric symbol representing {name}: {desc[:90]}"
    files = context.get("files") or []
    joined = " ".join(str(f).lower() for f in files)
    if any(tok in joined for tok in ("package.json", "tsconfig", "next.config")):
        return f"minimal geometric app window and code prism for {name}"
    if any(tok in joined for tok in ("pyproject.toml", "setup.py", "cargo.toml", "go.mod")):
        return f"minimal geometric interlocking blocks and spark for {name}"
    return f"clean abstract geometric emblem representing {name}"


def design_logo_concept(context: dict[str, Any], hint: str = "") -> tuple[str, tuple[str, str]]:
    """Design a unified flat icon ``(symbol, (color_name, color_hex))``."""
    project_id = str(context.get("project_id") or "")
    project_name = str(context.get("name") or "Project")
    clean_hint = (hint or "").strip()

    try:
        from openprogram.models.providers.streaming.background_llm import build_background_llm

        llm = build_background_llm(call_kind="project_logo", max_tokens=220)
    except Exception:
        llm = None

    if llm is not None:
        parts = [f"Project name: {project_name}"]
        if context.get("description"):
            parts.append(f"Description: {context['description']}")
        if clean_hint:
            parts.append(f"User visual hint: {clean_hint}")
        if context.get("files"):
            parts.append("Top-level entries: " + ", ".join(context["files"][:20]))
        if context.get("summary"):
            parts.append(f"Notes:\n{context['summary']}")
        try:
            reply = llm(_CONCEPT_SYSTEM_PROMPT, "\n".join(parts))
            parsed = _parse_concept_json(reply)
            if parsed is not None:
                palette = pick_palette(project_id, project_name, parsed["color"])
                return parsed["symbol"], palette
        except Exception:
            _log.debug("background LLM logo concept design failed; falling back", exc_info=True)

    return _fallback_symbol(context, clean_hint), pick_palette(project_id, project_name)


def _download_image_bytes(url: str) -> bytes:
    from openprogram.host.security.safe_http import safe_client

    with safe_client("tool.image_result.download") as client:
        with client.stream("GET", url) as response:
            response.raise_for_status()
            chunks = bytearray()
            for chunk in response.iter_bytes():
                chunks.extend(chunk)
                if len(chunks) > project_store.MAX_LOGO_BYTES:
                    raise ProjectLogoError("INVALID_IMAGE", tr("downloaded logo exceeds size limit",
                                                               "下载的图标超过大小上限"), 502)
            return bytes(chunks)


def _select_model(model: str | None) -> str:
    requested = (model or "").strip()
    available = available_image_models()
    if requested:
        known_ids = {item["id"] for item in available}
        if known_ids and requested not in known_ids:
            raise ProjectLogoError(
                "INVALID_MODEL",
                tr(f"Image model {requested!r} is not configured or enabled.", f"图像模型 {requested!r} 没有配置或启用。"),
                400,
            )
        return requested
    picked = default_image_model()
    if not picked:
        raise ProjectLogoError(
            "NO_IMAGE_MODEL",
            tr("No text-to-image model is configured in OpenProgram.", "OpenProgram 中没有配置文生图模型。"),
            400,
        )
    return picked


def _claim_in_flight(project_id: str) -> bool:
    with _in_flight_lock:
        if project_id in _in_flight:
            return False
        _in_flight.add(project_id)
        return True


def _release_in_flight(project_id: str) -> None:
    with _in_flight_lock:
        _in_flight.discard(project_id)


async def generate_project_logo(
    project_id: str,
    *,
    model: str | None = None,
    hint: str = "",
) -> dict[str, Any]:
    """Generate and persist a unified flat-style logo for ``project_id``."""
    project = await asyncio.to_thread(project_store.get_project, project_id)
    if project is None:
        raise ProjectLogoError("UNKNOWN_PROJECT", tr(f"Unknown project: {project_id}", f"没有项目 {project_id}"), 404)
    chosen_model = await asyncio.to_thread(_select_model, model)

    if not _claim_in_flight(project_id):
        raise ProjectLogoError(
            "ALREADY_GENERATING",
            tr(f"Logo generation is already running for project {project.name!r}.", f"正在为项目 {project.name!r} 生成图标。"),
            409,
        )

    try:
        def _prepare() -> tuple[str, str]:
            ctx = inspect_project_context(project)
            symbol, (color_name, color_hex) = design_logo_concept(ctx, hint=hint)
            return symbol, build_logo_prompt(symbol, color_name, color_hex)

        symbol, prompt = await asyncio.to_thread(_prepare)

        from openprogram.models.gateway import media
        from openprogram.models.gateway.conversion import GatewayError

        try:
            reply = await media.draw(
                {
                    "model": chosen_model,
                    "prompt": prompt,
                    "size": "1024x1024",
                    "n": 1,
                    "response_format": "b64_json",
                },
                harness="openprogram",
            )
        except GatewayError as exc:
            raise ProjectLogoError("GENERATION_FAILED", exc.message or str(exc), 502) from exc
        except Exception as exc:  # noqa: BLE001
            raise ProjectLogoError("GENERATION_FAILED", f"{type(exc).__name__}: {exc}", 502) from exc

        items = reply.get("data") or []
        first = items[0] if items and isinstance(items[0], dict) else {}
        raw = b""
        if first.get("b64_json"):
            try:
                raw = base64.b64decode(first["b64_json"])
            except ValueError as exc:
                raise ProjectLogoError("INVALID_IMAGE", tr(f"Invalid base64 image data: {exc}",
                                                           f"图像的 base64 数据无效：{exc}"), 502) from exc
        elif first.get("url"):
            try:
                raw = await asyncio.to_thread(_download_image_bytes, str(first["url"]))
            except ProjectLogoError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ProjectLogoError("GENERATION_FAILED", tr(f"Could not download generated logo: {exc}",
                                                               f"无法下载生成的图标：{exc}"), 502) from exc

        mime = sniff_image_mime(raw) if raw else None
        if mime is None:
            raise ProjectLogoError("INVALID_IMAGE", tr("Generated image was empty or in an unsupported format.",
                                                       "生成的图像为空，或格式不受支持。"), 502)

        updated = await asyncio.to_thread(project_store.set_project_logo, project_id, raw, mime)
        return {
            "ok": True,
            "project_id": updated.id,
            "logo_url": logo_url_for(updated),
            "logo_version": updated.logo_version,
            "model": reply.get("model") or chosen_model,
            "concept": symbol,
            "prompt": prompt,
        }
    finally:
        _release_in_flight(project_id)


async def generate_missing_project_logos(
    *,
    model: str | None = None,
    overwrite: bool = False,
    include_default: bool = False,
    on_project_done: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Generate flat-style logos for local visible projects."""
    chosen_model = await asyncio.to_thread(_select_model, model)
    projects = await asyncio.to_thread(project_store.list_projects)

    targets = []
    skipped: list[str] = []
    for project in projects:
        if project.hidden:
            continue
        if project.is_default and not include_default:
            skipped.append(project.id)
            continue
        if not project_store.folder_is_here(project):
            skipped.append(project.id)
            continue
        if getattr(project, "logo_file", "") and not overwrite:
            skipped.append(project.id)
            continue
        targets.append(project)

    semaphore = asyncio.Semaphore(2)
    generated: list[str] = []
    failed: list[dict[str, str]] = []

    async def _run_one(project_id: str) -> None:
        async with semaphore:
            try:
                await generate_project_logo(project_id, model=chosen_model)
            except ProjectLogoError as exc:
                failed.append({"project_id": project_id, "error": str(exc), "code": exc.code})
            except Exception as exc:  # noqa: BLE001
                failed.append({"project_id": project_id, "error": str(exc), "code": "GENERATION_FAILED"})
            else:
                generated.append(project_id)
                if on_project_done is not None:
                    try:
                        on_project_done(project_id)
                    except Exception:
                        _log.debug("on_project_done callback failed for %s", project_id, exc_info=True)

    await asyncio.gather(*(_run_one(project.id) for project in targets))
    return {
        "ok": True,
        "model": chosen_model,
        "generated": generated,
        "skipped": skipped,
        "failed": failed,
    }


def maybe_schedule_auto_logo(
    project_id: str,
    *,
    on_done: Optional[Callable[[str], None]] = None,
) -> bool:
    """Schedule background logo generation for a newly created project when enabled."""
    if not project_id or not auto_generate_enabled() or not has_image_model():
        return False
    project = project_store.get_project(project_id)
    if (
        project is None
        or project.is_default
        or project.hidden
        or not project_store.folder_is_here(project)
        or getattr(project, "logo_file", "")
    ):
        return False
    with _in_flight_lock:
        if project_id in _in_flight:
            return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False

    async def _runner() -> None:
        try:
            await generate_project_logo(project_id)
        except Exception:
            _log.debug("auto-logo generation skipped/failed for %s", project_id, exc_info=True)
            return
        if on_done is not None:
            try:
                on_done(project_id)
            except Exception:
                _log.debug("on_done callback failed for %s", project_id, exc_info=True)

    task = loop.create_task(_runner())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return True


__all__ = [
    "FLAT_PALETTE",
    "ProjectLogoError",
    "auto_generate_enabled",
    "available_image_models",
    "build_logo_prompt",
    "default_image_model",
    "design_logo_concept",
    "generate_missing_project_logos",
    "generate_project_logo",
    "generating_project_ids",
    "has_image_model",
    "inspect_project_context",
    "logo_url_for",
    "maybe_schedule_auto_logo",
    "pick_palette",
    "sniff_image_mime",
]
