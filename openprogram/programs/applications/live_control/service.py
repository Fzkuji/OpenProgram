"""The ``live_control`` service exposed to server routes via ``services.lookup``."""
from __future__ import annotations

import asyncio
import logging
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .executor import InputMode
    from .session import LiveControlSession, TransportMode

_log = logging.getLogger(__name__)
SERVICE = "live_control"
TOPIC = "live_control"
NOT_ENABLED = "Live Control is not enabled."
NO_MODEL = ("Live Control needs a model that reads pictures, and none can be used now. Connect one, or sign in again, "
            "under Settings > Model services.")
DEFAULT_MODE: InputMode = "background"
_REMEMBERED_MODES: frozenset[str] = frozenset({"background", "dry-run"})


class LiveControlError(RuntimeError):
    """Error surfaced to routes/UI with a stable code and optional macOS permission capability."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        capability: str | None = None,
        status_code: int = 409,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.capability = capability
        self.code = code or capability or "live_control_error"
        self.status_code = status_code


def _loaded_session():
    """Return the ``session`` submodule if already imported, avoiding eager startup imports."""
    return sys.modules.get(f"{__package__}.session")


def _load_runtime():
    """Import ``host`` and ``session`` off the event loop on first Live Control start."""
    from . import host, session

    return host, session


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


def _chosen(conversation: str) -> str:
    """The model picked under the input box: the conversation's, or the one a new conversation starts on."""
    from openprogram.runtime.conversation.session_settings.session_model import (
        new_session_chat_model, read_session_chat_model,
    )

    try:
        provider, model = read_session_chat_model(conversation) if conversation else (None, None)
        if not (provider and model):
            provider, model = new_session_chat_model()
        return f"{provider}/{model}" if provider and model else ""
    except Exception:
        _log.debug("failed to read the conversation's model", exc_info=True)
        return ""


def _ranked(planners: list[dict[str, str]], conversation: str = "") -> list[str]:
    """The models that could do the work, the best first: the one picked for the conversation, those known to operate
    a screen well, and then the others."""
    first = [_chosen(conversation), *_PREFERRED_PLANNERS]
    ids = [row["id"] for row in planners if row.get("id")]
    ids.sort(key=lambda ref: ref.startswith("openrouter/"))
    return list(dict.fromkeys([ref for ref in first if ref in ids] + ids))


def _usable(ref: str, conversation: str = "") -> bool:
    """Whether a request to this model can be sent now: its sign-in holds, and it is not out of quota."""
    from openprogram.models.auth.selection import NoUsableCredential, choose
    from openprogram.models.auth.types import AuthConfigError
    from openprogram.models.providers.catalog.metadata import is_configured

    provider, _, model = ref.partition("/")
    try:
        choose(provider, model, session_id=conversation, record=False)
    except NoUsableCredential:
        return False
    except AuthConfigError:
        return is_configured(provider)  # Without a stored key: one from the environment, or a local server.
    except Exception:
        _log.debug("could not tell whether %s can be used", ref, exc_info=True)
    return True


def work_model(conversation: str = "", tried: tuple[str, ...] = ()) -> str:
    """The best model that can be used now and was not tried yet, or ``""``."""
    return next((ref for ref in _ranked(_image_models(), conversation)
                 if ref not in tried and _usable(ref, conversation)), "")


def stand_in(model: str, conversation: str) -> str:
    """The name of ``model`` where another one is picked for the conversation, else ``""``."""
    from openprogram.models.auto_ref import is_auto_pick

    chosen = _chosen(conversation)
    if chosen in ("", model) or is_auto_pick(*chosen.split("/", 1)):
        return ""
    return model_name(model)


def model_name(model: str) -> str:
    return next((row["name"] for row in _image_models() if row["id"] == model), model)


def _image_models() -> list[dict[str, str]]:
    """The models that can be shown the screen."""
    from openprogram.models.providers.catalog.models import get_models
    try:
        return [{"id": f"{m.provider}/{m.id}", "name": m.name or f"{m.provider}/{m.id}", "provider": m.provider}
                for m in get_models() if "image" in (getattr(m, "input", None) or ("image",))]
    except Exception:
        _log.debug("failed to list planner models", exc_info=True)
        return []


def _available_models() -> dict[str, list[dict[str, str]]]:
    deciders: list[dict[str, str]] = [{"id": "local", "name": "Local heuristics (offline)"}]
    try:
        from openprogram.models.gateway.systemone import decision_models
        for row in decision_models():
            mid = str(row.get("id") or "")
            if mid:
                deciders.append({"id": mid, "name": str(row.get("name") or mid)})
    except Exception:
        _log.debug("failed to list decision models", exc_info=True)
    return {"planners": _image_models()[:120], "deciders": deciders}


class LiveControlService:
    """Service contract looked up by core server routes and host feature probes."""

    TOPIC = TOPIC
    LiveControlError = LiveControlError

    @staticmethod
    def support() -> dict[str, Any]:
        from . import host

        return host.support()

    @staticmethod
    def active() -> LiveControlSession | None:
        mod = _loaded_session()
        return mod.active() if mod is not None else None

    @staticmethod
    def get(session_id: str) -> LiveControlSession | None:
        mod = _loaded_session()
        return mod.get(session_id) if mod is not None else None

    @staticmethod
    def list_models() -> dict[str, list[dict[str, str]]]:
        return _available_models()

    @staticmethod
    def status() -> dict[str, Any]:
        from . import host

        sup = host.check_access()
        cur = LiveControlService.active()
        return {
            "available": bool(sup.get("available")),
            "reason": sup.get("reason") or "",
            "capability": sup.get("capability"),
            "code": sup.get("code"),
            "default_mode": saved_default_mode(),
            "active": cur.snapshot() if cur is not None else None,
            "models": _available_models(),
        }

    @staticmethod
    async def start(
        *,
        mode: InputMode | None = None,
        transport: TransportMode = "cascaded",
        target_app: str | None = None,
        display_id: int | None = None,
        planner_model: str = "",
        decider_model: str = "local",
        drive_consent: bool = False,
        realtime_model: str | None = None,
        ambient_filter: bool = False,
        conversation: str = "",
        draft_id: str = "",
        project_id: str = "",
        private: bool = False,
        continues: str = "",
        window_id: str = "",
        require_access: bool = True,
        **test_overrides: Any,
    ) -> LiveControlSession:
        resolved_mode: InputMode = saved_default_mode() if mode is None else mode
        if resolved_mode not in ("dry-run", "background", "drive"):
            raise LiveControlError(
                f"Unsupported mode {resolved_mode!r}.", code="invalid_mode", status_code=400
            )
        if transport not in ("cascaded", "realtime"):
            raise LiveControlError(f"Unsupported transport {transport!r}.", code="invalid_transport", status_code=400)
        host = sys.modules.get(f"{__package__}.host")
        session = _loaded_session()
        if host is None or session is None:
            host, session = await asyncio.to_thread(_load_runtime)
        if require_access:
            sup = await asyncio.to_thread(host.check_access)
            if not sup.get("available"):
                raise LiveControlError(
                    str(sup.get("reason") or "Permission required."),
                    capability=sup.get("capability"),
                    **({"code": sup["code"]} if sup.get("code") else {}),
                    status_code=409,
                )
        if not planner_model:
            planner_model = await asyncio.to_thread(work_model, conversation)
            if not planner_model and require_access:
                raise LiveControlError(
                    NO_MODEL,
                    code="no_model",
                    status_code=409,
                )
        # The microphone was switched on or off, which takes a new session. For the user it is still the same.
        before = session.get(continues) if continues else None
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
            conversation=before.conversation or conversation if before is not None else conversation,
            draft_id=draft_id,
            project_id=project_id,
            private=private,
            window_id=window_id,
            **test_overrides,
        )
        session.register_session(sess)
        if before is not None:
            sess.take_over(before)
        try:
            await sess.start()
        except BaseException:
            # Reading the screen, the border and the input listener may have started already.
            await sess.stop(reason=session.REPLACED if before is not None else "start_failed")
            if before is not None:
                sess.give_back(before)
            raise
        return sess

    @staticmethod
    async def stop(session_id: str, reason: str = "stopped") -> dict[str, Any] | None:
        mod = _loaded_session()
        if mod is None:
            return None
        sess = mod.get(session_id)
        if sess is None:
            return None
        await sess.stop(reason=reason)
        mod.clear_active(session_id)
        return sess.snapshot()

    @staticmethod
    async def stop_active(reason: str = "stopped") -> dict[str, Any] | None:
        mod = _loaded_session()
        if mod is None:
            return None
        cur = mod.stoppable()
        if cur is None:
            return None
        await cur.stop(reason=reason)
        mod.clear_active(cur.id)
        return cur.snapshot()
