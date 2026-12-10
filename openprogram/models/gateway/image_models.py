"""The models the gateway draws with for an agent's own list, the default one first.

An agent that lists image models of its own (Pi's extension, Alma's image
generation) is given these, and the one the gateway draws with when none is
picked.

After yetone/magpie ``internal/gateway/image_mcp_models.go`` (``ImageModel``,
``ImageModels``, ``mediaModels``) and ``draw.go`` (``drawer``, ``Drawer``,
``AutoDrawer``, ``gptImageGen``, ``gptImageGenOf``) (MIT License, Copyright
(c) yetone).

The models are ``media.py``'s image models (``/v1/images/generations``
draws with each). The one the gateway draws with (:func:`drawer`) is
magpie's Automatic, as OpenProgram has no setting naming one: the cheapest
of them by the price its provider's list gives (input and output per million
tokens), a newer release before an older one at the same price, one whose
price isn't known after every priced one. A GPT Image a newer one set up
supersedes is never its choice, and a GPT Image with no price is costed as
the newest priced one, as OpenAI prices them alike.
"""
from __future__ import annotations

import re
from typing import Any

from . import media

#: The cost of a model whose price isn't known: after every priced one.
_UNPRICED = 1e9


def gpt_image_gen(model_id: str) -> tuple[float, int] | None:
    """A model's place among OpenAI's image models (magpie ``gptImageGenOf``):
    its version (dall-e and chatgpt-image unversioned, under every
    gpt-image), then its variant (the base or Sunburst over Flare over
    mini); ``None`` for any other model."""
    name = model_id.rsplit("/", 1)[-1].lower()
    variant = 0 if "mini" in name else 1 if "flare" in name else 2
    if not name.startswith("gpt-image-"):
        if name.startswith(("dall-e", "chatgpt-image")):
            return 0.0, 0
        return None
    found = re.match(r"[0-9.]*", name[len("gpt-image-"):])
    try:
        return float(found.group(0) if found else ""), variant
    except ValueError:
        return None


def _cost(row: dict[str, Any]) -> float | None:
    """A model's input and output price per million tokens, ``None`` when its
    list gives none."""
    total = float(row.get("input_cost") or 0) + float(row.get("output_cost") or 0)
    if total <= 0 and isinstance(row.get("price"), dict):
        total = float(row["price"].get("input") or 0) + float(row["price"].get("output") or 0)
    return total if total > 0 else None


def _drawer_for(found: list[dict[str, Any]]) -> str:
    newest: tuple[float, int] | None = None
    newest_priced: tuple[float, int] | None = None
    family_cost = 0.0
    for model in found:
        gen = gpt_image_gen(model["model"])
        if gen is None:
            continue
        if newest is None or newest < gen:
            newest = gen
        cost = _cost(model["row"])
        if cost is not None and (newest_priced is None or newest_priced < gen):
            newest_priced, family_cost = gen, cost
    best, best_cost, best_date = "", 0.0, ""
    for model in found:
        gen = gpt_image_gen(model["model"])
        if gen is not None and newest is not None and gen < newest:
            continue  # superseded by a newer GPT Image set up
        cost = _cost(model["row"])
        if cost is None:
            cost = family_cost if gen is not None and newest_priced is not None else _UNPRICED
        released = str(model["row"].get("release_date") or "")
        if not best or cost < best_cost or (cost == best_cost and released > best_date):
            best, best_cost, best_date = model["id"], cost, released
    return best


def drawer() -> str:
    """The model the gateway draws with when a request names none,
    ``provider/model``; ``""`` when no provider draws (magpie ``AutoDrawer``)."""
    return _drawer_for(media.media_models("image"))


def image_models() -> list[dict[str, Any]]:
    """The models ``/v1/images/generations`` draws with, the one it draws with
    by default first (magpie ``ImageModels``): ``{"id": "provider/model",
    "name": "<model> · <provider>", "images"}``, ``images`` saying it takes
    images to draw from."""
    found = media.media_models("image")
    first = _drawer_for(found)
    found.sort(key=lambda model: model["id"] != first)
    out = []
    for model in found:
        inputs = [str(kind) for kind in model["row"].get("input_modalities") or [] if kind]
        out.append({"id": model["id"], "name": f"{model['name']} · {media._provider_label(model['provider'])}",
                    "images": "image" in inputs or bool(model["row"].get("vision"))})
    return out
