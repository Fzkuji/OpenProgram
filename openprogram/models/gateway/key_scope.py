"""Whether a model a subagent pick moves a turn to may serve it.

After yetone/magpie ``internal/gateway/agy_subagent.go`` (``agySubagentPick``:
``idOff``, ``Unserved``, ``keyHolds``) and ``internal/provider/
desktop_subagent.go`` (``Unserved``) (MIT License, Copyright (c) yetone).

A pick (agy's subagent model, Claude Desktop's subagent model) is kept, and
the turn served on the model it asked for, when the picked model is turned
off in OpenProgram or OpenProgram doesn't serve it now; the reason is shown
where the pick is, so it isn't taken as working. OpenProgram's gateway keys
are not held to some models, as magpie's can be: every key may use every
model served, so the request's headers never refuse a model by themselves.
"""
from __future__ import annotations

from typing import Any

from .conversion import REF_PREFIX

#: The reason a pick to a model turned off in OpenProgram is kept.
DISABLED = "it is disabled in OpenProgram"
#: The reason a pick to a model OpenProgram doesn't serve is kept.
UNSERVED = "OpenProgram doesn't serve it now"


def _served() -> set[str]:
    from .conversion import enabled_model_refs
    return {row["id"] for row in enabled_model_refs()}


def _listed(ref: str) -> bool:
    """A model in its provider's model list, enabled or not."""
    provider, _, model_id = ref.partition("/")
    if not provider or not model_id:
        return False
    try:
        from openprogram.models.listing.listing import list_models_for_provider
        rows = list_models_for_provider(provider, cached_only=True)
    except Exception:  # noqa: BLE001 - a list that can't be read lists nothing
        return False
    return any(str(row.get("id") or "") == model_id for row in rows)


def key_allows(request_headers: Any, model: str) -> str:
    """Why the request may not be served on ``model`` (``provider/model``):
    ``""`` when it may; :data:`DISABLED` for a model in its provider's list
    that is turned off; :data:`UNSERVED` for any other model not served.
    ``request_headers`` are the request's, which name its key: no key is
    held to some models here, so they refuse nothing."""
    del request_headers  # every gateway key may use every model served
    ref = (model or "").strip().removeprefix(REF_PREFIX)
    if not ref:
        return UNSERVED
    try:
        served = _served()
    except Exception:  # noqa: BLE001 - no catalog: nothing is served
        served = set()
    if ref in served:
        return ""
    return DISABLED if _listed(ref) else UNSERVED
