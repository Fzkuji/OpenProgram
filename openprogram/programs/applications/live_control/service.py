"""The ``live_control`` service exposed to server routes via ``services.lookup``."""
from __future__ import annotations

import logging
from typing import Any

from . import macos_capture, session
from .executor import InputMode

_log = logging.getLogger(__name__)
SERVICE = "live_control"
NOT_ENABLED = "Live Control is not enabled."
DEFAULT_MODE: InputMode = "background"
_REMEMBERED_MODES: frozenset[str] = frozenset({"background", "dry-run"})


def saved_default_mode() -> InputMode:
    """Return the persisted Live Control mode (``background`` or ``dry-run``).

    ``drive`` is never remembered and always requires fresh consent per session.
    """
    try:
        from openprogram.state.user import config as user_config

        raw = (user_config.read_config().get("live_control") or {}).get("mode")
        if isinstance(raw, str) and raw in _REMEMBERED_MODES:
            return raw  # type: ignore[return-value]
    except Exception:
        _log.debug("failed to read live_control.mode setting", exc_info=True)
    return DEFAULT_MODE


def remember_mode(mode: str) -> None:
    """Persist ``background`` or ``dry-run`` as ``live_control.mode``; never persist ``drive``."""
    if mode not in _REMEMBERED_MODES:
        return
    try:
        from openprogram.state.user import config as user_config

        cfg = user_config.read_config()
        section = cfg.get("live_control")
        if not isinstance(section, dict):
            section = {}
            cfg["live_control"] = section
        if section.get("mode") == mode:
            return
        section["mode"] = mode
        user_config.write_config(cfg)
    except Exception:
        _log.debug("failed to persist live_control.mode setting", exc_info=True)


def remember_planner_model(model_ref: str) -> None:
    """Persist ``live_control.planner_model`` when the user switches planner models."""
    cleaned = str(model_ref or "").strip()
    if not cleaned:
        return
    try:
        from openprogram.state.user import config as user_config

        cfg = user_config.read_config()
        section = cfg.get("live_control")
        if not isinstance(section, dict):
            section = {}
            cfg["live_control"] = section
        if section.get("planner_model") == cleaned:
            return
        section["planner_model"] = cleaned
        user_config.write_config(cfg)
    except Exception:
        _log.debug("failed to persist live_control.planner_model setting", exc_info=True)


_PREFERRED_PLANNERS: tuple[str, ...] = (
    "openai-codex/gpt-6.1-terra",
    "openai-codex/gpt-6.3-astra",
    "openai-codex/gpt-6.2-astra",
    "openai-codex/gpt-6.1-sol",
    "openai/gpt-6.1-terra",
    "boottoken/claude-fable-5-1",
    "boottoken/claude-opus-5-5",
    "anthropic/claude-sonnet-4-6",
    "google-vertex/gemini-4-neon",
    "google-vertex/gemini-4-carbon",
    "google/gemini-2.5-flash",
)


def _pick_default_planner(planners: list[dict[str, str]]) -> str:
    """Pick the best available vision/computer-use planner model.

    Prefers an explicit ``live_control.planner_model`` config override, then
    proven computer-use / vision models (such as ``openai-codex/gpt-6.1-terra``),
    then the user's configured default chat model, and only falls back to
    ``planners[0]`` when none of those are present.
    """
    if not planners:
        return ""
    by_id = {row["id"]: row["id"] for row in planners if row.get("id")}
    try:
        from openprogram.state.user import config as user_config

        cfg = user_config.read_config()
        saved = (cfg.get("live_control") or {}).get("planner_model")
        if isinstance(saved, str) and saved.strip() in by_id:
            return saved.strip()
        default_provider = str(cfg.get("default_provider") or "").strip()
        default_model = str(cfg.get("default_model") or "").strip()
        default_ref = f"{default_provider}/{default_model}" if default_provider and default_model else ""
    except Exception:
        default_ref = ""
    for candidate in _PREFERRED_PLANNERS:
        if candidate in by_id:
            return candidate
    if default_ref and default_ref in by_id:
        return default_ref
    for row in planners:
        mid = row.get("id") or ""
        if mid and not mid.startswith("openrouter/"):
            return mid
    return planners[0]["id"]


def _available_models() -> dict[str, list[dict[str, str]]]:
    planners: list[dict[str, str]] = []
    deciders: list[dict[str, str]] = [{"id": "local", "name": "Local heuristics (offline)"}]
    try:
        from openprogram.models.providers.catalog.models import get_models
        for m in get_models():
            ref = f"{m.provider}/{m.id}"
            planners.append({"id": ref, "name": m.name or ref, "provider": m.provider})
    except Exception:
        _log.debug("failed to list planner models", exc_info=True)
    try:
        from openprogram.models.gateway.systemone import decision_models
        for row in decision_models():
            mid = str(row.get("id") or "")
            if mid:
                deciders.append({"id": mid, "name": str(row.get("name") or mid)})
    except Exception:
        _log.debug("failed to list decision models", exc_info=True)
    return {"planners": planners[:120], "deciders": deciders}


class LiveControlService:
    """Service contract looked up by core server routes and host feature probes."""

    TOPIC = session.TOPIC
    LiveControlError = session.LiveControlError

    @staticmethod
    def support() -> dict[str, Any]:
        return macos_capture.support()

    @staticmethod
    def active() -> session.LiveControlSession | None:
        return session.active()

    @staticmethod
    def get(session_id: str) -> session.LiveControlSession | None:
        return session.get(session_id)

    @staticmethod
    def list_models() -> dict[str, list[dict[str, str]]]:
        return _available_models()

    @staticmethod
    def remember_planner_model(model_ref: str) -> None:
        remember_planner_model(model_ref)

    @staticmethod
    def status() -> dict[str, Any]:
        sup = macos_capture.check_access()
        cur = session.active()
        return {
            "available": bool(sup.get("available")),
            "reason": sup.get("reason") or "",
            "capability": sup.get("capability"),
            "default_mode": saved_default_mode(),
            "active": cur.snapshot() if cur is not None else None,
            "models": _available_models(),
        }

    @staticmethod
    async def start(
        *,
        mode: InputMode | None = None,
        transport: session.TransportMode = "cascaded",
        target_app: str | None = None,
        display_id: int | None = None,
        planner_model: str = "",
        decider_model: str = "local",
        drive_consent: bool = False,
        realtime_model: str | None = None,
        ambient_filter: bool = False,
        require_access: bool = True,
        **test_overrides: Any,
    ) -> session.LiveControlSession:
        resolved_mode: InputMode = saved_default_mode() if mode is None else mode
        if resolved_mode not in ("dry-run", "background", "drive"):
            raise session.LiveControlError(
                f"Unsupported mode {resolved_mode!r}.", code="invalid_mode", status_code=400
            )
        if transport not in ("cascaded", "realtime"):
            raise session.LiveControlError(f"Unsupported transport {transport!r}.", code="invalid_transport", status_code=400)
        if require_access:
            sup = macos_capture.check_access()
            if not sup.get("available"):
                raise session.LiveControlError(
                    str(sup.get("reason") or "Permission required."),
                    capability=sup.get("capability"),
                    status_code=409,
                )
        if not planner_model:
            models = _available_models()["planners"]
            planner_model = _pick_default_planner(models)
        sess = session.LiveControlSession(
            mode=resolved_mode,
            transport=transport,
            target_app=target_app,
            display_id=display_id,
            planner_model=planner_model,
            decider_model=decider_model,
            drive_consent=drive_consent,
            realtime_model=realtime_model,
            ambient_filter=ambient_filter,
            **test_overrides,
        )
        session.register_session(sess)
        try:
            await sess.start()
        except Exception:
            session.clear_active(sess.id)
            raise
        return sess

    @staticmethod
    async def stop(session_id: str, reason: str = "stopped") -> dict[str, Any] | None:
        sess = session.get(session_id)
        if sess is None:
            return None
        await sess.stop(reason=reason)
        session.clear_active(session_id)
        return sess.snapshot()

    @staticmethod
    async def stop_active(reason: str = "stopped") -> dict[str, Any] | None:
        cur = session.stoppable()
        if cur is None:
            return None
        await cur.stop(reason=reason)
        session.clear_active(cur.id)
        return cur.snapshot()
