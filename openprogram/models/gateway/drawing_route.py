"""The model an image Codex's tool asks for is drawn with: the provider that served Codex's turn.

After yetone/magpie ``internal/gateway/drawing_route.go`` and ``draw.go``
(``drawsFamily``, ``drawnAs``) (MIT License, Copyright (c) yetone). Codex's
image tool names a bare model (``gpt-image-2``) and the turn it is of
(``x-codex-image-turn-id``). The image is drawn on the provider that served
that turn (the routing trace's latest turn of Codex with that id, else in
its session; ``trace.codex_turn``) when it draws that model: its own image
model of that id, one of its list's that ends in ``/<id>`` (a relay's
``openai/gpt-image-2``), or one of the family its list draws already
(``gpt-image-*``, ``grok-imagine-image*``). Otherwise, as for a turn that
failed (it served nothing), the gateway's own pick draws it
(``image_models.drawer``); with none, the request is told so. Any other
agent's request, or one naming ``provider/model``, is drawn as it names.
"""
from __future__ import annotations

from typing import Any

from .conversion import REF_PREFIX, GatewayError

#: The header Codex names the turn an image is of in.
TURN_HEADER = "x-codex-image-turn-id"
#: The image families a provider draws any newer one of (magpie ``codexDrawerFamily``, ``grokDrawerFamily``).
FAMILIES = ("gpt-image-", "grok-imagine-image")


def codex_drawing_provider(agent: str, headers: Any) -> str:
    """The provider that served the Codex turn an image is of; ``""`` for
    none known, or a turn that failed."""
    from . import trace
    raw = str(headers.get(TURN_HEADER) or "").strip()
    turn = trace.drawing_turn_id(raw)
    session = trace.session_of(headers)
    if raw and not turn or not turn and not session:
        return ""
    route = trace.default.codex_turn(agent, session, turn)
    if route is None or route.done and route.failed:
        return ""
    served = route.tries[-1].served if route.tries else ""
    return (served or route.served).partition("/")[0] or route.provider


def draws_family(models: list[dict[str, Any]], model: str) -> bool:
    """Whether a provider whose image models are ``models`` draws ``model``,
    one of a family it draws already (magpie ``drawsFamily``)."""
    family = next((f for f in FAMILIES if model.startswith(f)), "")
    return bool(family) and any(m["model"].rsplit("/", 1)[-1].startswith(family) for m in models)


def drawing_model(agent: str, headers: Any, asked: Any) -> Any:
    """The model ref an image request is drawn with (magpie ``drawingModel``)."""
    value = str(asked or "").strip().removeprefix(REF_PREFIX)
    if agent not in {"codex", "codex_cli"} or "/" in value:
        return asked
    from . import image_models, media
    preferred = codex_drawing_provider(agent, headers)
    if preferred and value:
        models = [m for m in media.media_models("image") if m["provider"] == preferred]
        for m in models:
            if m["model"] == value:
                return m["id"]
        drawn = next((m for m in models if m["model"].endswith("/" + value)), None)
        if drawn is not None:
            return drawn["id"]
        if draws_family(models, value):
            return f"{preferred}/{value}"
    picked = image_models.drawer()
    if picked:
        return picked
    raise GatewayError(400, "invalid_request", "no model to draw with: Codex's provider has no matching image "
                                               "model and OpenProgram has no image model enabled")


__all__ = ["FAMILIES", "TURN_HEADER", "codex_drawing_provider", "draws_family", "drawing_model"]
